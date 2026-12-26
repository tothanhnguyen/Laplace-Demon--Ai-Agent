"""ChatGPT plan wire contract and durable accounting, without network access."""

import asyncio
import json
from dataclasses import replace
from functools import partial
from time import time

import httpx
import pytest
from sqlalchemy import select

from laplace.config import Settings
from laplace.db import init_db, reset_engine_for_tests, session_scope
from laplace.llm.base import BudgetStop
from laplace.llm.chatgpt_auth import ChatGPTError
from laplace.llm.chatgpt_provider import ChatGPTProvider
from laplace.models import LLMCall
from laplace.services.budget import AttemptRecorder, TurnBudget

_MODEL = "gpt-6.1-sol"
_TOKEN = "private-test-credential"
_MESSAGES = [{"role": "user", "content": "private-prompt"}]


def _sse(kind, **fields):
    event = json.dumps({"type": kind, **fields}, ensure_ascii=False)
    return f"event: {kind}\r\ndata: {event}\r\n\r\n".encode()


def _completed(**overrides):
    response = {
        "model": f"{_MODEL}-snapshot",
        "status": "completed",
        "usage": {"input_tokens": 42, "output_tokens": 9},
        **overrides,
    }
    return _sse("response.completed", response=response)


def _rows():
    with session_scope() as session:
        return list(session.scalars(select(LLMCall).order_by(LLMCall.id)))


class _Store:
    def __init__(self):
        self.calls = []
        self.error = None

    def access_token(self, account, *, timeout):
        self.calls.append((account, timeout))
        if self.error:
            raise ChatGPTError(self.error)
        return _TOKEN


@pytest.fixture
def plan(monkeypatch):
    reset_engine_for_tests("sqlite:///:memory:")
    init_db()
    settings = Settings(_env_file=None, max_cost_per_task=0, llm_max_completion_tokens=64)
    budget = TurnBudget(settings)
    options = budget.call_options(AttemptRecorder(budget, user_id=None, request_message_id=None))
    requests = []
    replies = []

    def send(request):
        requests.append((request, _rows()[-1].accounting_status))
        return replies.pop(0)

    client = partial(httpx.AsyncClient, transport=httpx.MockTransport(send))
    monkeypatch.setattr(httpx, "AsyncClient", client)
    store = _Store()
    yield ChatGPTProvider(store, "selected", _MODEL), store, options, budget, requests, replies
    reset_engine_for_tests(None)


class _Chunks(httpx.AsyncByteStream):
    async def __aiter__(self):
        wire = (
            b": keepalive\r\n\r\n"
            + _sse("response.created", response={})
            + _sse("response.output_text.delta", delta='{"answer":"')
            + _sse("response.output_text.delta", delta='được"}')
            + _completed()
        )
        for byte in wire:
            yield bytes([byte])


def test_single_plan_request_settles_alias_after_completed_event(plan):
    provider, store, options, budget, requests, replies = plan
    reset = int(time()) + 600
    replies.append(httpx.Response(200, stream=_Chunks(), headers={
        "x-ratelimit-limit-tokens": "800", "x-ratelimit-remaining-tokens": "725",
        "x-codex-primary-used-percent": "37", "x-codex-primary-window-minutes": "300",
        "x-codex-primary-reset-at": str(reset),
        "x-codex-secondary-used-percent": "nan", "x-codex-secondary-window-minutes": "10080",
        "x-codex-secondary-reset-at": str(reset),
    }))
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}}
    messages = [{"role": "system", "content": "private-system"}, *_MESSAGES]
    result = provider.complete(messages, options=options, json_schema=schema)
    (request, status), = requests
    assert status == "reserved" and request.method == "POST"
    assert str(request.url) == "https://api.openai.com/v1/responses"
    assert request.headers["Authorization"] == f"Bearer {_TOKEN}"
    assert request.headers["Accept"] == "text/event-stream"
    assert len(store.calls) == 1 and store.calls[0][0] == "selected"
    assert 0 < store.calls[0][1] <= options.attempt_timeout_seconds
    body = json.loads(request.content)
    instructions = body.pop("instructions")
    assert "private-system" in instructions and json.dumps(schema) in instructions
    assert body == {
        "model": _MODEL, "input": _MESSAGES, "stream": True, "store": False,
        "text": {"format": {"type": "json_object"}},
    }
    assert result.parsed == {"answer": "được"}
    row, = _rows()
    assert row.provider == "chatgpt" and row.accounting_status == "settled"
    assert row.model == result.model == f"{_MODEL}-snapshot"
    assert result.attempt_ids == (row.id,)
    assert row.prompt_tokens == result.prompt_tokens == budget.prompt_tokens == 42
    assert row.completion_tokens == result.completion_tokens == budget.completion_tokens == 9
    assert row.cost_usd == row.budget_charge_usd == result.cost_usd == budget.known_cost_usd == 0
    assert budget.physical_attempts == budget.logical_calls == 1 and not budget.unknown_attempts
    detail = json.loads(row.accounting_detail)
    assert detail["pricing_version"] == "chatgpt-plan" and detail["usage_known"] is True
    assert detail["requested_model"] == _MODEL and detail["returned_model"] == result.model
    assert detail["token_limit"] == 800 and detail["tokens_remaining"] == 725
    assert detail["plan_account"] == "selected"
    assert detail["plan_windows"] == {"300": [37, reset]}
    assert "private-" not in row.accounting_detail and _TOKEN not in request.content.decode()


def test_completed_output_without_deltas_is_not_a_json_request(plan):
    provider, _, options, _, requests, replies = plan
    output = [{"type": "message", "content": [{"type": "output_text", "text": "answer"}]}]
    replies.append(httpx.Response(200, content=_completed(output=output)))
    result = provider.complete(_MESSAGES, options=options)
    assert result.content == "answer" and result.parsed is None
    assert json.loads(requests[0][0].content) == {
        "model": _MODEL, "input": _MESSAGES, "stream": True, "store": False,
    }


@pytest.mark.parametrize(("status", "end", "reason"), [
    (401, b"private-error", "chatgpt_auth"),
    (403, b"private-error", "chatgpt_auth"),
    (429, b"private-error", "chatgpt_limit"),
    (503, b"private-error", "provider_error"),
    (200, b"", "provider_error"),
    (200, b"data: [DONE]\n\n", "provider_error"),
    (200, b"data: private-malformed-event\n\n", "provider_error"),
    (200, _sse("response.incomplete", response={}), "provider_error"),
    (200, _completed(status="failed"), "provider_error"),
    (200, _sse("error", code="invalid_token", message="private-error"), "chatgpt_auth"),
    (200, _sse("response.failed", response={"error": {
        "code": "subscription_sharing_usage_limit_exceeded", "message": "private-error",
    }}), "chatgpt_limit"),
    (200, _sse("response.failed", response={"error": {
        "code": "subscription_sharing_usage_unavailable", "message": "private-error",
    }}), "provider_error"),
])
def test_no_partial_output_or_retries_on_http_or_stream_failure(plan, status, end, reason):
    provider, _, options, budget, requests, replies = plan
    partial_text = _sse("response.output_text.delta", delta="private-partial")
    replies.append(httpx.Response(status, content=partial_text + end))
    with pytest.raises(BudgetStop) as stopped:
        provider.complete(_MESSAGES, options=options)
    assert stopped.value.reason == reason
    assert len(requests) == budget.physical_attempts == budget.unknown_attempts == 1
    row, = _rows()
    assert row.accounting_status == "unknown" and row.budget_charge_usd == 0
    assert "private-" not in str(stopped.value) + row.accounting_detail


@pytest.mark.parametrize("usage", [None, {}, {"input_tokens": 10, "output_tokens": False}])
def test_unknown_usage_is_not_a_free_success(plan, usage):
    provider, _, options, budget, requests, replies = plan
    wire = _sse("response.output_text.delta", delta="answer") + _completed(usage=usage)
    replies.append(httpx.Response(200, content=wire))
    with pytest.raises(BudgetStop) as stopped:
        provider.complete(_MESSAGES, options=options)
    assert stopped.value.reason == "budget_unavailable"
    row, = _rows()
    assert row.accounting_status == "unknown" and budget.unknown_attempts == 1
    assert json.loads(row.accounting_detail)["usage_known"] is False
    with pytest.raises(BudgetStop):
        provider.complete(_MESSAGES, options=options)
    assert len(requests) == 1


@pytest.mark.parametrize("oversize", [True, False])
def test_stream_byte_guard_and_reported_token_limit_are_independent(plan, oversize):
    provider, _, options, budget, requests, replies = plan
    delta = "x" * 4096 if oversize else "ok"
    wire = _sse("response.output_text.delta", delta=delta) + _completed()
    replies.append(httpx.Response(200, content=wire))
    with pytest.raises(BudgetStop) as stopped:
        provider.complete(_MESSAGES, options=replace(options, max_completion_tokens=8))
    assert stopped.value.reason == "output_limit" and len(requests) == 1
    row, = _rows()
    assert row.accounting_status == ("unknown" if oversize else "settled")
    assert budget.completion_tokens == (0 if oversize else 9)


def test_attempt_deadline_cancels_live_stream(plan):
    provider, _, options, _, requests, replies = plan

    class SlowStream(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            for _ in range(100):
                yield b": keepalive\n\n"
                await asyncio.sleep(0.005)
            yield _sse("response.output_text.delta", delta="late") + _completed()

        async def aclose(self):
            self.closed = True

    stream = SlowStream()
    replies.append(httpx.Response(200, stream=stream))
    with pytest.raises(BudgetStop) as stopped:
        provider.complete(_MESSAGES, options=replace(options, attempt_timeout_seconds=0.05))
    assert stopped.value.reason == "provider_error" and stream.closed
    assert len(requests) == 1 and _rows()[0].accounting_status == "unknown"


def test_missing_authorization_cannot_send_or_reserve_inference(plan):
    provider, store, options, _, requests, _ = plan
    store.error = "not_connected"
    with pytest.raises(BudgetStop) as stopped:
        provider.complete(_MESSAGES, options=options)
    assert stopped.value.reason == "chatgpt_auth"
    assert requests == [] and _rows() == []
