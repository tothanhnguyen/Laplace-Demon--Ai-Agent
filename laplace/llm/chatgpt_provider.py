"""One cancellable, non-stored Responses stream billed to the selected ChatGPT plan."""

import asyncio
import json
import re
import time
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import httpx

from laplace.llm.base import BudgetStop, CallOptions, LLMResult
from laplace.llm.chatgpt_auth import ChatGPTError, ChatGPTStore
from laplace.llm.openai_provider import _token_quota, _valid_tokens

_URL = "https://api.openai.com/v1/responses"
_MAX_STREAM_BYTES = 4 * 1024 * 1024  # Includes SSE framing, reasoning and repeated final output.


def _payload(model: str, messages: list[dict[str, str]], schema: dict | None) -> dict[str, Any]:
    instructions = [m["content"] for m in messages if m["role"] == "system"]
    payload = {
        "model": model,
        "input": [m for m in messages if m["role"] != "system"],
        "store": False,
        "stream": True,
    }
    if schema is not None:
        # Agent schemas are not restricted to the strict structured-output subset.
        instructions.append(
            "Return only one JSON object matching this schema:\n" + json.dumps(schema)
        )
        payload["text"] = {"format": {"type": "json_object"}}
    if instructions:
        payload["instructions"] = "\n\n".join(instructions)
    return payload


async def _events(response: httpx.Response) -> AsyncIterator[dict]:
    """Bound even an unterminated SSE line, preserving split UTF-8 and multi-line data."""
    size = 0
    pending = bytearray()
    data = []
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        if size > _MAX_STREAM_BYTES:
            raise BudgetStop("output_limit")
        pending.extend(chunk)
        start = 0
        while (end := pending.find(b"\n", start)) >= 0:
            line = pending[start:end].rstrip(b"\r")
            start = end + 1
            if line.startswith(b"data:"):
                data.append(line[5:].lstrip(b" "))
            elif not line and data:
                body = b"\n".join(data)
                data.clear()
                if body == b"[DONE]":
                    return
                yield json.loads(body)
        del pending[:start]


def _error_reason(code: str | None) -> str:
    if code in {"subscription_sharing_usage_limit_exceeded", "rate_limit_exceeded"}:
        return "chatgpt_limit"
    if code in {
        "subscription_sharing_invalid_user", "subscription_sharing_user_not_eligible",
        "chatpass_v2_scope_not_authorized", "chatpass_v2_invalid_authorization_context",
        "invalid_token", "token_expired",
    }:
        return "chatgpt_auth"
    return "provider_error"


async def _consume(response: httpx.Response, max_bytes: int) -> tuple[str, dict]:
    if response.status_code in (401, 403):
        raise BudgetStop("chatgpt_auth")
    if response.status_code == 429:
        raise BudgetStop("chatgpt_limit")
    if response.status_code != 200:
        raise BudgetStop("provider_error")
    parts = []
    size = 0
    async for event in _events(response):
        kind = event["type"]
        if kind == "response.output_text.delta":
            delta = event["delta"]
            size += len(delta.encode())
            if size > max_bytes:
                raise BudgetStop("output_limit")
            parts.append(delta)
        elif kind in ("response.failed", "response.incomplete", "error"):
            error = event.get("response", {}).get("error") or event.get("error") or event
            raise BudgetStop(_error_reason(error.get("code")))
        elif kind == "response.completed":
            final = event["response"]
            if final.get("error") or final.get("status", "completed") != "completed":
                raise BudgetStop("provider_error")
            if final.get("output"):
                parts = [
                    part["text"] for item in final.get("output", [])
                    if item.get("type") == "message" for part in item["content"]
                    if part.get("type") == "output_text"
                ]
            return "".join(parts), final
    raise BudgetStop("provider_error")


def _plan_windows(headers: httpx.Headers) -> dict[str, tuple[float, int]]:
    """Never infer a plan limit from token counts or a rate-limit status."""
    windows = {}
    for slot in ("primary", "secondary"):
        prefix = f"x-codex-{slot}-"
        minutes = headers.get(prefix + "window-minutes")
        if minutes not in ("300", "10080"):
            continue
        try:
            used = float(headers[prefix + "used-percent"])
            reset = int(headers[prefix + "reset-at"])
        except (KeyError, ValueError, OverflowError):
            continue
        if 0 <= used <= 100 and time.time() < reset <= time.time() + int(minutes) * 60 + 60:
            windows[minutes] = (used, reset)
    return windows


async def _request(
    token: str, payload: dict, timeout: float, max_bytes: int,
) -> tuple[str, dict, httpx.Headers]:
    headers = {"Authorization": f"Bearer {token}", "Accept": "text/event-stream"}
    async with asyncio.timeout(timeout), httpx.AsyncClient(trust_env=False, timeout=None) as client:
        async with client.stream("POST", _URL, headers=headers, json=payload) as response:
            content, final = await _consume(response, max_bytes)
            return content, final, response.headers


class ChatGPTProvider:
    name = "chatgpt"

    def __init__(self, store: ChatGPTStore, account: str, model: str):
        self._store = store
        self._account = account
        self.model = model

    def complete(
        self,
        messages: list[dict[str, str]],
        *,
        options: CallOptions,
        json_schema: dict[str, Any] | None = None,
    ) -> LLMResult:
        options.check()
        try:
            token = self._store.access_token(
                self._account,
                timeout=min(options.attempt_timeout_seconds, options.remaining_seconds()),
            )
        except ChatGPTError as exc:
            options.check()
            reason = "provider_error" if exc.code == "unavailable" else "chatgpt_auth"
            raise BudgetStop(reason) from None
        options.check()
        payload = _payload(self.model, messages, json_schema)
        # Plan inference does not accept an output-token parameter. The cap is
        # for local admission and reconciliation only, never sent to OpenAI.
        attempt = options.observer.begin(
            call_group_id=str(uuid4()), attempt_index=0, provider=self.name,
            requested_model=self.model, pricing={self.model: (0.0, 0.0)},
            pricing_version="chatgpt-plan", plan_account=self._account,
            payload={**payload, "max_completion_tokens": options.max_completion_tokens},
        )
        started = time.monotonic()
        model = prompt = completion = quota = None
        windows = None
        outcome = "success"
        # Byte guard for streaming memory, not a token estimate. Only the
        # terminal usage includes the actual output count (including reasoning).
        max_bytes = 16 * options.max_completion_tokens
        try:
            options.check()
            timeout = min(options.attempt_timeout_seconds, options.remaining_seconds())
            if timeout <= 0:
                raise BudgetStop("time_limit")
            content, final, headers = asyncio.run(_request(token, payload, timeout, max_bytes))
            quota = _token_quota(headers)
            windows = _plan_windows(headers)
            reported = final.get("model")
            if token in content or (isinstance(reported, str) and token in reported):
                raise BudgetStop("provider_error")
            content_size = len(content.encode())
            if isinstance(reported, str) and re.fullmatch(r"[\w./:-]{1,128}", reported):
                model = reported
            usage = final.get("usage")
            if not isinstance(usage, dict):
                usage = {}
            if _valid_tokens(usage.get("input_tokens")):
                prompt = usage["input_tokens"]
            if _valid_tokens(usage.get("output_tokens")):
                completion = usage["output_tokens"]
        except BudgetStop as exc:
            outcome = "interrupted" if exc.reason in {"cancelled", "time_limit"} else exc.reason
        except Exception:
            # Never surface transport exceptions, provider bodies or partial text.
            outcome = "provider_error"
        latency = int((time.monotonic() - started) * 1000)
        try:
            options.observer.finish(
                attempt, returned_model=model, prompt_tokens=prompt, completion_tokens=completion,
                latency_ms=latency, outcome=outcome, token_quota=quota, plan_windows=windows,
            )
        except BudgetStop:
            raise
        except Exception:
            raise BudgetStop("budget_unavailable") from None
        if outcome != "success":
            if outcome == "interrupted":
                options.check()
                raise BudgetStop("time_limit")
            if options.remaining_seconds() <= 0:
                raise BudgetStop("time_limit")
            raise BudgetStop(outcome)
        options.check()
        if model is None or prompt is None or completion is None:
            raise BudgetStop("budget_unavailable")
        if completion > options.max_completion_tokens or content_size > max_bytes:
            raise BudgetStop("output_limit")
        if not content:
            raise BudgetStop("provider_error")
        parsed = None
        if json_schema is not None:
            try:
                value = json.loads(content)
                if isinstance(value, dict):
                    parsed = value
            except (ValueError, RecursionError):
                pass  # Caller owns validation and repair.
        return LLMResult(
            model=model, content=content, parsed=parsed, prompt_tokens=prompt,
            completion_tokens=completion, latency_ms=latency, attempt_ids=(attempt,),
            extra={"finish_reason": "stop"},
        )
