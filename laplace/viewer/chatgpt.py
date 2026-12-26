"""ChatGPT connections and activity for the authenticated dashboard account."""

import re
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from sqlalchemy import case, func, select
from starlette.concurrency import run_in_threadpool

from laplace.accounts import configured, current_account
from laplace.db import session_scope
from laplace.llm.chatgpt_auth import ChatGPTError, ChatGPTStore, callback_query
from laplace.models import LLMCall, User
from laplace.settings_store import SettingsStoreError
from laplace.viewer.common import parse_json
from laplace.viewer.settings_routes import _HEADERS, _fields, _form

_COOKIE = "__Host-laplace-openai"
_ACCOUNT = re.compile(r"[a-f0-9]{32}")
_MESSAGES = {
    "connected": "Đã kết nối. Chọn model và tài khoản Telegram của bạn để áp dụng.",
    "default": "Từ lượt tiếp theo, agent sẽ dùng ChatGPT cho bạn trên Telegram.",
    "renamed": "Đã cập nhật tên kết nối.",
    "invalid_label": "Chọn tên khác, không quá 48 ký tự.",
    "applied": "Đã áp dụng ChatGPT cho chat riêng từ lượt tiếp theo.",
    "disabled": "Đã tắt định tuyến ChatGPT. Phiên đăng nhập vẫn được giữ.",
    "logout": "Đã ngắt kết nối ChatGPT.",
    "revoke": "Đã xoá phiên trên VM. Hãy thu hồi quyền trong ChatGPT để hoàn tất.",
    "invalid_state": "Phiên đăng nhập không hợp lệ hoặc quá 10 phút. Hãy đăng nhập lại.",
    "invalid_callback": "URL không hợp lệ. Sao chép toàn bộ địa chỉ từ tab 127.0.0.1 rồi dán lại.",
    "access_denied": "Chưa được cấp quyền. Cấu hình bot không đổi.",
    "invalid_client": "OpenAI không xác nhận ứng dụng. Hãy thử kết nối mới.",
    "invalid_identity": "Không xác minh được danh tính. Hãy dùng đúng tài khoản đã kết nối.",
    "missing_scope": "Chưa có quyền sử dụng gói ChatGPT. Kiểm tra gói và cấp lại quyền.",
    "models_unavailable": "Chưa tải được danh sách model ChatGPT. Hãy tải lại trang.",
    "not_connected": "Phiên ChatGPT đã ngắt. Hãy kết nối lại.",
    "invalid_grant": "Phiên ChatGPT đã hết hạn. Hãy đăng nhập lại.",
    "stale": "Cấu hình đã thay đổi. Hãy kiểm tra lại trước khi lưu.",
    "invalid": "Hãy chọn model và tài khoản Telegram hợp lệ.",
    "unavailable": "Không thể kết nối ChatGPT. Hãy thử lại sau.",
    "storage_error": "Không thể truy cập kho phiên bảo mật trên VM.",
}


def cookie_name(name: str) -> str:
    account = current_account()
    return f"{name}-{account.id}" if account else name


def call_scope():
    """Never include unowned attempts or CLI history in an account's usage."""
    if not configured():
        return True
    account = current_account()
    if not account or not account.active or account.disabled or not account.telegram_id:
        return False
    return LLMCall.user_id.in_(select(User.id).where(User.telegram_user_id == account.telegram_id))


def _users():
    query = select(User.id, User.telegram_user_id, User.username).where(User.telegram_user_id > 0)
    account = current_account()
    if configured():
        if not account or not account.active or account.disabled or not account.telegram_id:
            return []
        query = query.where(User.telegram_user_id == account.telegram_id)
    with session_scope() as db:
        users = db.execute(query.order_by(User.id)).all()
    if account and account.telegram_id and not users:
        # Pairing can precede the first inference (and hence the first users row).
        return [SimpleNamespace(id="self", telegram_user_id=account.telegram_id, username=None)]
    return users


def _activity(account: str, now: datetime) -> list[dict]:
    """Local rolling usage is distinct from provider-wide quota snapshots."""
    stamp = now.astimezone(UTC).replace(tzinfo=None)
    detail = case((func.json_valid(LLMCall.accounting_detail), LLMCall.accounting_detail))
    filters = (
        call_scope(),
        LLMCall.provider == "chatgpt",
        LLMCall.created_at.between(stamp - timedelta(days=7), stamp),
        func.json_extract(detail, "$.plan_account") == account,
    )
    periods = [("300", "5 giờ"), ("10080", "7 ngày")]
    with session_scope() as db:
        latest = db.scalar(
            select(func.json_extract(detail, "$.plan_windows")).where(
                *filters, func.json_type(detail, "$.plan_windows") == "object",
            ).order_by(LLMCall.id.desc()).limit(1)
        )
        counters = []
        for minutes, _ in periods:
            recent = LLMCall.created_at >= stamp - timedelta(minutes=int(minutes))
            counters.extend((
                func.count().filter(recent),
                func.count().filter(recent, LLMCall.accounting_status != "settled"),
                func.sum(LLMCall.prompt_tokens).filter(recent),
                func.sum(LLMCall.completion_tokens).filter(recent),
            ))
        totals = db.execute(select(*counters).where(*filters)).one()
    windows = parse_json(latest) or {}
    rows = []
    for i, (minutes, label) in enumerate(periods):
        count, unknown, inputs, outputs = totals[i * 4:(i + 1) * 4]
        row = dict(label=label, calls=count, unknown=unknown, inputs=inputs or 0,
                   outputs=outputs or 0, tokens=(inputs or 0) + (outputs or 0))
        if minutes in windows:
            used, reset = windows[minutes]
            if reset > now.timestamp():
                row.update(left=round(100 - used, 2), reset=datetime.fromtimestamp(reset, UTC))
        rows.append(row)
    return rows


def plan_view(auth: ChatGPTStore, snapshot: dict, account: str, status: str) -> dict:
    view = {"accounts": [], "models": {}, "users": [], "notice": _MESSAGES.get(status)}
    try:
        accounts = auth.accounts()
        view["accounts"] = accounts
        selected = account or snapshot["chatgpt_account"]
        current = next((a for a in accounts if a["id"] == selected), None)
        if current is None and accounts:
            current = accounts[-1]
        view["current"] = current
        if current and current["connected"]:
            view["activity"] = _activity(current["id"], datetime.now(UTC))
            view["models"] = auth.models(current["id"])
            view["users"] = _users()
    except ChatGPTError as exc:
        view["error"] = _MESSAGES.get(exc.code, _MESSAGES["unavailable"])
    return view


def _back(status: str, account: str = ""):
    params = {"provider": "openai", "oauth": status}
    if account:
        params["account"] = account
    return RedirectResponse("/ai?" + urlencode(params) + "#configure", 303, headers=_HEADERS)


def register(app: FastAPI, stores, csrf, trusted, deny):
    @app.get("/ai/openai/helper")
    def helper(request: Request):
        if not trusted(request):
            return deny(403)
        return FileResponse(Path(__file__).resolve().parents[2] / "scripts" / "openai_callback.py",
                            filename="openai_callback.py", media_type="text/plain",
                            headers=_HEADERS)

    @app.get("/ai/openai/return")
    def callback_page(request: Request):
        if not trusted(request) or not request.cookies.get(cookie_name(_COOKIE)):
            return deny(403)
        # Strip the fragment before sending a same-origin form. Do not log the code.
        nonce = secrets.token_urlsafe(24)
        return HTMLResponse(f'''<!doctype html><html lang="vi"><meta charset="utf-8">
<title>OpenAI · Laplace</title><p>Đang xác minh đăng nhập ChatGPT…</p>
<form action="/ai/openai/finish" method="post">
<input type="hidden" name="csrf_token" value="{csrf(request)}">
<input type="hidden" name="callback"></form>
<script nonce="{nonce}">
const form = document.forms[0];
form.elements.callback.value = location.hash.slice(1);
history.replaceState(null, '', location.pathname);
form.submit();
</script></html>''', headers={**_HEADERS, 'Content-Security-Policy': (
            f"default-src 'none'; script-src 'nonce-{nonce}'; "
            "frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
        )})

    def execute(action: str, data: dict, binding: str):
        account = data.get("account", "")
        if account and not _ACCOUNT.fullmatch(account):
            raise ValueError
        store, auth = stores()
        if auth is None:
            return deny(403)
        cookie_key = cookie_name(_COOKIE)
        if action == "start":
            url, cookie = auth.begin(account)
            response = RedirectResponse(url, 303, headers=_HEADERS)
            response.set_cookie(cookie_key, cookie, max_age=600, secure=True, httponly=True,
                                samesite="lax")
            return response
        if action in {"finish", "paste"}:
            query = data["callback"]
            if action == "paste":
                query = callback_query(query)
            try:
                params = _fields(query.encode(), limit=16384, allowed={
                    "code", "state", "iss", "client_id", "error", "scope", "error_description",
                    "error_uri", "session_state",
                })
            except ValueError:
                raise ChatGPTError("invalid_callback") from None
            if (not params.get("state") or ("code" in params) == ("error" in params)
                    or not (params.get("code") or params.get("error"))
                    or any(not v.isprintable() for v in params.values())):
                raise ChatGPTError("invalid_callback")
            first = not auth.accounts()
            account = auth.finish(params, binding)
            response = _back("connected", account)
            response.delete_cookie(cookie_key, secure=True, httponly=True, samesite="lax")
            if first:
                response.set_cookie(cookie_name("__Host-plan-welcome"), "1", max_age=60,
                                    secure=True, httponly=True, samesite="lax")
            return response
        if action == "rename":
            auth.rename(account, data["label"])
            return _back("renamed", account)
        if action in {"apply", "default"}:
            owner = next((u.telegram_user_id for u in _users() if str(u.id) == data["user"]), 0)
            if not owner or not account or data["model"] not in auth.models(account):
                raise SettingsStoreError("invalid")
            store.save_chatgpt(
                revision=data["revision"], account=account, owner=owner,
                model=data["model"], scope="owner" if action == "default" else "private",
            )
            return _back("default" if action == "default" else "applied", account)
        if action == "disable":
            store.save_chatgpt(revision=data["revision"], account="", owner=0, model="")
            return _back("disabled", account)
        if not account:
            raise ValueError
        snapshot = store.snapshot()
        if snapshot["chatgpt_account"] == account:
            store.save_chatgpt(revision=data["revision"], account="", owner=0, model="")
        return _back("logout" if auth.logout(account) else "revoke", account)

    fields = {
        "start": {"account"}, "finish": {"callback"}, "paste": {"callback"},
        "disable": {"revision"},
        "apply": {"revision", "account", "user", "model"}, "logout": {"revision", "account"},
        "default": {"revision", "account", "user", "model"}, "rename": {"account", "label"},
    }

    @app.post("/ai/openai/{action}")
    async def change(request: Request, action: str):
        if not trusted(request) or action not in fields:
            return deny(403)
        try:
            data = await _form(request, fields[action] | {"csrf_token"})
            if not secrets.compare_digest(data.pop("csrf_token").encode(), csrf(request).encode()):
                return deny(403)
            binding = request.cookies.get(cookie_name(_COOKIE), "")
            if action == "finish" and not binding:
                return deny(403)
            if action == "paste" and not binding:
                return _back("invalid_state")
            return await run_in_threadpool(execute, action, data, binding)
        except (ChatGPTError, SettingsStoreError) as exc:
            return _back(exc.code if exc.code in _MESSAGES else "unavailable")
        except ValueError:
            return deny(400)
