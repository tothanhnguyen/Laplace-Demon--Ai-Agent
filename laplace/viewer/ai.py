"""Agent-only management behind an authenticated HTTPS proxy, never the bot .env."""

from __future__ import annotations

import os
import re
import secrets
from datetime import UTC, datetime

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from jinja2 import pass_context
from sqlalchemy import case, func, select
from starlette.concurrency import run_in_threadpool

from laplace.accounts import account_directory, configured, current_account
from laplace.config import MAX_COMPLETION_TOKENS, Settings, configured_secrets
from laplace.db import session_scope
from laplace.llm.chatgpt_auth import ChatGPTStore
from laplace.llm.presets import PRESETS
from laplace.models import LLMCall
from laplace.settings_store import SettingsStore, SettingsStoreError
from laplace.viewer import chatgpt
from laplace.viewer.common import make_safe_text, parse_json
from laplace.viewer.settings_routes import _HEADERS, _form


@pass_context
def _account_safe_text(context, value):
    """Cache the redactor on this request, never on the shared Jinja environment."""
    request = context.get("request")
    safe_text = getattr(request.state, "safe_text", None) if request else None
    if safe_text is None:
        safe_text = make_safe_text(configured_secrets())
        if request:
            request.state.safe_text = safe_text
    return safe_text(value)


def _allowed(provider: str) -> bool:
    account = current_account()
    return provider in PRESETS and (provider != "router9" or not account or account.admin)


def _usage(provider: str, model: str) -> dict:
    now = datetime.now(UTC).replace(tzinfo=None)
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    scope = chatgpt.call_scope()
    with session_scope() as db:
        rows = db.execute(
            select(
                LLMCall.provider, LLMCall.model, func.count().label("attempts"),
                func.sum(LLMCall.prompt_tokens).label("inputs"),
                func.sum(LLMCall.completion_tokens).label("outputs"),
                func.sum(case((LLMCall.accounting_status.in_(("unknown", "reserved")), 1),
                              else_=0)).label("unknown"),
            ).where(scope, LLMCall.created_at.between(start, now))
            .group_by(LLMCall.provider, LLMCall.model).order_by(func.max(LLMCall.id).desc())
        ).all()
        last = db.execute(
            select(LLMCall.created_at, LLMCall.accounting_detail)
            .where(scope, LLMCall.provider == provider, LLMCall.model == model,
                   LLMCall.accounting_status == "settled")
            .order_by(LLMCall.id.desc()).limit(1)
        ).first()
    quota = None
    if last:
        detail = parse_json(last.accounting_detail)
        if isinstance(detail, dict):
            limit, left = detail.get("token_limit"), detail.get("tokens_remaining")
            if type(limit) is int and type(left) is int and 0 <= left <= limit and limit > 0:
                quota = (left, limit, last.created_at)
    return {
        "rows": rows, "month": start.strftime("%m/%Y"), "quota": quota,
        "inputs": sum(r.inputs for r in rows), "outputs": sum(r.outputs for r in rows),
        "unknown": sum(r.unknown for r in rows),
    }


def register(app: FastAPI, templates: Jinja2Templates) -> None:
    directory = os.environ.get("LAPLACE_AI_CONFIG_DIR")
    origin = os.environ.get("LAPLACE_AI_ORIGIN", "")
    token = os.environ.get("LAPLACE_AI_PROXY_TOKEN", "")
    auth_dir = os.environ.get("LAPLACE_CHATGPT_DIR")
    multi = configured()
    if multi:
        templates.env.filters["safe_text"] = _account_safe_text
    if (not directory and not multi) or not re.fullmatch(r"https://[a-z0-9.-]+", origin):
        return
    if len(token) < 32:
        return
    legacy_csrf = "" if multi else secrets.token_urlsafe(32)
    templates.env.globals["ai_enabled"] = True

    def csrf(request: Request) -> str:
        return getattr(request.state, "logout_csrf", legacy_csrf)

    def stores():
        account = current_account()
        if multi:
            if not account or not account.active or account.disabled:
                raise SettingsStoreError("invalid")
            try:
                ai_path = account_directory("ai", account)
                auth_path = account_directory("chatgpt", account) if (
                    auth_dir or not account.admin
                ) else ""
            except (KeyError, OSError):
                raise SettingsStoreError("io") from None
        else:
            ai_path, auth_path = directory, auth_dir
        return SettingsStore.for_agent(ai_path), ChatGPTStore(auth_path) if auth_path else None

    def gemini_limits(store: SettingsStore) -> tuple[int, int] | None:
        # This endpoint reports context limits, NOT account quota. No inference call.
        settings = store.agent_settings(Settings())
        if settings.llm_provider != "gemini":
            return None
        response = httpx.get(
            f"https://generativelanguage.googleapis.com/v1beta/models/{settings.llm_model}",
            headers={"x-goog-api-key": settings.gemini_api_key}, timeout=4, trust_env=False,
        )
        response.raise_for_status()
        data = response.json()
        if isinstance(data, dict):
            counts = data.get("inputTokenLimit"), data.get("outputTokenLimit")
            if all(type(count) is int and count > 0 for count in counts):
                return counts
        return None

    def trusted(request: Request) -> bool:
        if multi:
            account = current_account()
            if (not account or not account.active or account.disabled or not csrf(request)
                    or account != getattr(request.state, "account", None)):
                return False
        values = request.headers.getlist("x-laplace-admin")
        return (
            request.headers.getlist("host") == [origin[8:]] and len(values) == 1
            and secrets.compare_digest(values[0].encode(), token.encode())
            and (request.method == "GET" or request.headers.getlist("origin") == [origin])
        )

    def deny(status: int):
        return PlainTextResponse("Không thể truy cập cấu hình AI. Hãy tải lại trang qua HTTPS.",
                                 status_code=status, headers=_HEADERS)

    if auth_dir or multi:
        chatgpt.register(app, stores, csrf, trusted, deny)

    @app.get("/ai")
    def connections(request: Request, provider: str = "", status: str = "",
                    method: str = "", account: str = "", oauth: str = ""):
        if not trusted(request):
            return deny(403)
        try:
            store, auth = stores()
            snapshot = store.snapshot()
            providers = {p["name"]: p for p in snapshot["providers"] if _allowed(p["name"])}
            active = providers.get(snapshot["provider"])
            if not provider and auth and snapshot["chatgpt_account"] and method != "key":
                provider = "openai"
            selected = providers.get(provider) if provider else active or providers["gemini"]
            if not selected:
                return deny(400)
            limits = None
            if snapshot["provider"] == "gemini" and active["has_key"]:
                try:
                    limits = gemini_limits(store)
                except (httpx.HTTPError, ValueError):
                    pass  # Missing metadata must not prevent replacing a broken credential.
        except SettingsStoreError:
            return deny(503)
        plan = None
        headers = _HEADERS
        if auth and selected["name"] == "openai" and method != "key":
            plan = chatgpt.plan_view(auth, snapshot, account, oauth)
            welcome = chatgpt.cookie_name("__Host-plan-welcome")
            plan["welcome"] = request.cookies.get(welcome) == "1"
            headers = {**_HEADERS, "Content-Security-Policy": (
                "frame-ancestors 'none'; base-uri 'none'; "
                "form-action 'self' https://auth.openai.com"
            )}
        response = templates.TemplateResponse(request, "ai.html", {
            "oauth_enabled": bool(auth), "plan": plan, "origin": origin,
            "snapshot": snapshot, "providers": providers.values(), "active": active,
            "selected": selected, "csrf": csrf(request), "status": status, "multi": multi,
            "max_tokens": MAX_COMPLETION_TOKENS, "limits": limits,
            "usage": _usage(snapshot["provider"], snapshot["model"]),
        }, headers=headers)
        if plan and plan["welcome"]:
            response.delete_cookie(welcome, secure=True, httponly=True)
        return response

    @app.post("/ai")
    async def save(request: Request):
        if not trusted(request):
            return deny(403)
        try:
            fields = await _form(request, {
                "csrf_token", "revision", "provider", "model", "api_key",
                "max_completion_tokens", "monthly_token_target",
            })
            supplied = fields.pop("csrf_token")
            if not secrets.compare_digest(supplied.encode(), csrf(request).encode()):
                return deny(403)
            cap = fields.pop("max_completion_tokens")
            if not _allowed(fields["provider"]) or not re.fullmatch(r"[0-9]{1,4}", cap):
                raise ValueError
            store, _ = await run_in_threadpool(stores)
            await run_in_threadpool(store.save_llm, max_completion_tokens=int(cap), **fields)
            if not multi:
                templates.env.filters["safe_text"] = make_safe_text(configured_secrets())
            status = "saved"
        except SettingsStoreError as exc:
            status = exc.code
        except ValueError:
            return deny(400)
        method = f"&provider={fields['provider']}&method=key"
        return RedirectResponse(f"/ai?status={status}{method}", status_code=303, headers=_HEADERS)
