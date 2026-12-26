"""Opt-in local administration: guarded forms, never credential projections."""

from __future__ import annotations

import ipaddress
import re
import secrets
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from laplace.settings_store import SettingsStore, SettingsStoreError

_MAX_BODY = 16_384
_MAX_QUERY = 1_024
_ERROR_CODES = {"stale", "overridden", "invalid", "io"}
_MESSAGES = {
    "llm_saved": "Đã lưu cấu hình LLM cho lần khởi động bot tiếp theo.",
    "telegram_saved": "Đã lưu token Telegram cho lần khởi động bot tiếp theo.",
    "stale": "File đã thay đổi. Hãy tải lại trang rồi nhập lại thay đổi.",
    "overridden": (
        "Environment đang ghi đè phần này. Bỏ override ở nguồn deployment rồi mở lại Settings."
    ),
    "invalid": (
        "Chưa lưu: kiểm tra provider, model và credential; "
        "provider thật cần API key đã lưu hoặc mới."
    ),
    "io": (
        "Không thể đọc hoặc ghi cấu hình. "
        "Kiểm tra quyền và cấu trúc file .env rồi tải lại trang."
    ),
}
_HEADERS = {
    "Cache-Control": "no-store",
    # Chrome needs same-origin referrers to retain Origin on native form POSTs.
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "frame-ancestors 'none'; form-action 'self'; base-uri 'none'",
}


def _error(status: int) -> Response:
    return PlainTextResponse(
        "Không thể thực hiện yêu cầu Settings. Tải lại trang từ địa chỉ loopback của viewer.",
        status_code=status, headers=_HEADERS,
    )


def _authority(value: str) -> tuple[str, int | None]:
    """Parse only literal loopback authorities, including bracketed IPv6."""
    match = re.fullmatch(r"(?:\[([0-9a-fA-F:.]+)\]|([0-9.]+))(?::([0-9]+))?", value)
    if match is None:
        raise ValueError
    host = match[1] or match[2]
    address = ipaddress.ip_address(host)
    if not address.is_loopback or (address.version == 6) != bool(match[1]):
        raise ValueError
    port = int(match[3]) if match[3] is not None else None
    if port is not None and not 1 <= port <= 65_535:
        raise ValueError
    return host, port


def _trusted(request: Request) -> bool:
    # The server must disable proxy-header rewriting; forwarded headers are not identity.
    try:
        if request.client is None or not ipaddress.ip_address(request.client.host).is_loopback:
            return False
        hosts = request.headers.getlist("host")
        if len(hosts) != 1 or request.scope["scheme"] not in {"http", "https"}:
            return False
        host, port = _authority(hosts[0])
        scheme = request.scope["scheme"]
        default_port = 443 if scheme == "https" else 80
        expected = (scheme, host, port or default_port)
        for header in ("origin", "referer"):
            values = request.headers.getlist(header)
            if len(values) > 1:
                return False
            if not values:
                continue
            value = values[0]
            if any(c.isspace() or ord(c) < 32 for c in value):
                return False
            source = urlsplit(value)
            source_host, source_port = _authority(source.netloc)
            if source.scheme not in {"http", "https"}:
                return False
            if header == "origin" and value != f"{source.scheme}://{source.netloc}":
                return False
            source_default = 443 if source.scheme == "https" else 80
            if (source.scheme, source_host, source_port or source_default) != expected:
                return False
        return True
    except (ValueError, UnicodeError):
        return False


def _fields(raw: bytes, *, limit: int, allowed: set[str]) -> dict[str, str]:
    if len(raw) > limit:
        raise ValueError
    text = raw.decode("utf-8", errors="strict")
    if re.search(r"%(?![0-9a-fA-F]{2})", text):
        raise ValueError
    fields = parse_qs(
        text, keep_blank_values=True, strict_parsing=True,
        encoding="utf-8", errors="strict", max_num_fields=len(allowed),
    )
    if set(fields) - allowed or any(len(values) != 1 for values in fields.values()):
        raise ValueError
    return {key: values[0] for key, values in fields.items()}


async def _form(
    request: Request, allowed: set[str], *, optional: frozenset[str] = frozenset(),
) -> dict[str, str]:
    if request.scope["query_string"]:
        raise ValueError
    types = request.headers.getlist("content-type")
    if len(types) != 1 or types[0].split(";", 1)[0].strip().lower() != (
        "application/x-www-form-urlencoded"
    ):
        raise ValueError
    lengths = request.headers.getlist("content-length")
    if len(lengths) > 1:
        raise ValueError
    if lengths and (not lengths[0].isdigit() or int(lengths[0]) > _MAX_BODY):
        raise ValueError
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > _MAX_BODY:
            raise ValueError
        body.extend(chunk)
    fields = _fields(bytes(body), limit=_MAX_BODY, allowed=allowed | optional)
    if not allowed.issubset(fields):
        raise ValueError
    return fields


def register(app: FastAPI, templates: Jinja2Templates, store: SettingsStore) -> None:
    """Register administration only for an explicitly enabled native viewer."""
    csrf_token = secrets.token_urlsafe(32)

    @app.middleware("http")
    async def local_settings_boundary(request: Request, call_next):
        path = request.scope["path"]
        if path != "/settings" and not path.startswith("/settings/"):
            return await call_next(request)
        if not _trusted(request):
            return _error(403)
        try:
            response = await call_next(request)
        except Exception:
            # This credential boundary must not leak raw exceptions into server logs or HTML.
            return _error(503)
        response.headers.update(_HEADERS)
        return response

    @app.get("/settings", response_class=Response)
    def settings(request: Request):
        try:
            query = _fields(
                request.scope["query_string"], limit=_MAX_QUERY, allowed={"provider", "status"},
            )
            if "status" in query and query["status"] not in _MESSAGES:
                return _error(400)
            snapshot = store.snapshot()
            providers = {provider["name"]: provider for provider in snapshot["providers"]}
            if "provider" in query and query["provider"] not in providers:
                return _error(400)
            selected = providers.get(query.get("provider", snapshot["provider"]))
            if selected is None:
                selected = providers["mock"]
            model = selected["default_model"]
            if "provider" not in query and snapshot["model"] in selected["models"]:
                model = snapshot["model"]
            saved_provider = providers.get(snapshot["provider"])
            status = query.get("status", "")
            return templates.TemplateResponse(request, "settings.html", {
                "snapshot": snapshot, "selected": selected, "selected_model": model,
                "saved_provider": saved_provider, "csrf_token": csrf_token,
                "message": _MESSAGES.get(status, ""), "is_error": status in _ERROR_CODES,
            }, headers=_HEADERS)
        except (ValueError, UnicodeError):
            return _error(400)
        except SettingsStoreError:
            return _error(503)

    async def save(request: Request, *, telegram: bool) -> Response:
        allowed = {"csrf_token", "revision", "token"} if telegram else {
            "csrf_token", "revision", "provider", "model", "api_key",
        }
        try:
            fields = await _form(request, allowed)
        except (ValueError, UnicodeError):
            return _error(400)
        if not secrets.compare_digest(fields.pop("csrf_token").encode(), csrf_token.encode()):
            return _error(403)
        try:
            if telegram:
                await run_in_threadpool(store.save_telegram, **fields)
            else:
                await run_in_threadpool(store.save_llm, **fields)
            status = "telegram_saved" if telegram else "llm_saved"
        except SettingsStoreError as exc:
            status = exc.code if exc.code in _ERROR_CODES else "io"
        return RedirectResponse(f"/settings?status={status}", status_code=303, headers=_HEADERS)

    @app.post("/settings/llm", response_class=Response)
    async def save_llm(request: Request):
        return await save(request, telegram=False)

    @app.post("/settings/telegram", response_class=Response)
    async def save_telegram(request: Request):
        return await save(request, telegram=True)
