"""Opt-in dashboard login behind the trusted HTTPS proxy (single viewer worker)."""

from __future__ import annotations

import os
import re
import secrets
from collections import deque
from time import monotonic
from urllib.parse import urlencode

import bcrypt
from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from laplace.accounts import Accounts, account_scope, configured
from laplace.viewer.settings_routes import _HEADERS, _fields, _form

_LOGIN_COOKIE = "__Host-laplace-login"
_SESSION_COOKIE = "__Host-laplace-session"
_LOGIN_TTL = 10 * 60
_SESSION_TTL = 8 * 3600
_MAX_SESSIONS = 256
_ATTEMPTS_PER_MINUTE = 8
# Canonical bcrypt salt and checksum padding; cap work even for a misconfigured hash.
_BCRYPT = re.compile(
    r"\$2[aby]\$(?:0[4-9]|1[0-6])\$[./A-Za-z0-9]{21}[.Oeu][./A-Za-z0-9]{30}[.CGKOSWaeimquy26]"
)


def _destination(path: str) -> str:
    # Never relay arbitrary query strings, fragments or callback credentials to /login.
    if re.fullmatch(
        r"/(?:(?:tasks|conversations)(?:/[0-9]+)?|stats|evals(?:/[\w-]+)?|ai|personal|account)",
        path, flags=re.ASCII,
    ):
        return path
    return "/tasks"


def _deny(status: int = 403) -> Response:
    return PlainTextResponse("Yêu cầu không hợp lệ. Hãy tải lại trang qua HTTPS.",
                             status_code=status, headers=_HEADERS)


class _Sessions:
    """Bounded, insertion-ordered, fixed lifetime. Only accessed on the ASGI event loop."""

    def __init__(self, name: str, ttl: int, limit: int):
        self.name = name
        self.ttl = ttl
        self.limit = limit
        self.entries: dict[str, tuple[float, str, int]] = {}

    def csrf(self, request: Request) -> str:
        key = request.cookies.get(self.name, "")
        entry = self.entries.get(key)
        if entry and entry[0] > monotonic():
            return entry[1]
        self.entries.pop(key, None)
        return ""

    def account_id(self, request: Request) -> int:
        return self.entries[request.cookies[self.name]][2]

    def invalidate(self, account_id: int) -> None:
        for key, entry in list(self.entries.items()):
            if entry[2] == account_id:
                del self.entries[key]

    def issue(self, response: Response, csrf: str, account_id: int = 0) -> None:
        if len(self.entries) >= self.limit:
            del self.entries[next(iter(self.entries))]
        key = secrets.token_urlsafe(32)
        self.entries[key] = (monotonic() + self.ttl, csrf, account_id)
        response.set_cookie(self.name, key, max_age=self.ttl, secure=True, httponly=True,
                            samesite="lax")

    def revoke(self, request: Request, response: Response) -> None:
        self.entries.pop(request.cookies.get(self.name, ""), None)
        response.delete_cookie(self.name, secure=True, httponly=True, samesite="lax")


def register(app: FastAPI, templates: Jinja2Templates) -> None:
    enabled = os.environ.get("LAPLACE_DASHBOARD_AUTH", "0")
    if enabled == "0":
        if configured():
            raise ValueError("Accounts require LAPLACE_DASHBOARD_AUTH=1")
        return
    if enabled != "1":
        raise ValueError("Invalid LAPLACE_DASHBOARD_AUTH")

    user = os.environ.get("LAPLACE_DASHBOARD_USER", "")
    password_hash = os.environ.get("LAPLACE_DASHBOARD_HASH", "")
    origin = os.environ.get("LAPLACE_AI_ORIGIN", "")
    proxy = os.environ.get("LAPLACE_AI_PROXY_TOKEN", "")
    host = origin.removeprefix("https://")
    if not user or user.strip() != user or not user.isprintable() or len(user) > 256:
        raise ValueError("Invalid LAPLACE_DASHBOARD_USER")
    if not _BCRYPT.fullmatch(password_hash):
        raise ValueError("Invalid LAPLACE_DASHBOARD_HASH")
    if not origin.startswith("https://") or len(host) > 253 or not all(
        re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in host.split(".")
    ):
        raise ValueError("Invalid LAPLACE_AI_ORIGIN")
    if not re.fullmatch(r"[!-~]{32,}", proxy):
        raise ValueError("Invalid LAPLACE_AI_PROXY_TOKEN")

    accounts = Accounts() if configured() else None
    templates.env.globals["accounts_enabled"] = bool(accounts)
    challenges = _Sessions(_LOGIN_COOKIE, _LOGIN_TTL, 256)
    sessions = _Sessions(_SESSION_COOKIE, _SESSION_TTL, _MAX_SESSIONS)
    attempts: deque[float] = deque()
    registrations: deque[float] = deque()

    def limited(bucket: deque[float]) -> bool:
        now = monotonic()
        while bucket and bucket[0] <= now - 60:
            bucket.popleft()
        if len(bucket) >= _ATTEMPTS_PER_MINUTE:
            return True
        bucket.append(now)
        return False

    @app.middleware("http")
    async def dashboard_boundary(request: Request, call_next):
        headers = request.headers
        tokens = headers.getlist("x-laplace-admin")
        if (headers.getlist("host") != [host] or len(tokens) != 1
                or not secrets.compare_digest(tokens[0].encode(), proxy.encode())
                or (request.method != "GET" and headers.getlist("origin") != [origin])):
            return _deny()

        path = request.scope["path"]
        csrf = sessions.csrf(request)
        public = path == "/login" or (accounts and path == "/register")
        if public and request.method in {"GET", "POST"}:
            if csrf:
                if request.method == "GET":
                    return RedirectResponse("/tasks", 303, headers=_HEADERS)
                return _deny()
        elif not csrf:
            if request.method != "GET":
                return _deny()
            query = urlencode({"next": _destination(path)})
            return RedirectResponse(f"/login?{query}", 303, headers=_HEADERS)
        else:
            request.state.logout_csrf = csrf
            if accounts:
                account = await run_in_threadpool(accounts.get, sessions.account_id(request))
                if not account or account.disabled:
                    response = RedirectResponse("/login", 303, headers=_HEADERS)
                    sessions.revoke(request, response)
                    return response
                if not account.active and path not in ("/activate", "/logout"):
                    if request.method != "GET":
                        return _deny()
                    return RedirectResponse("/activate", 303, headers=_HEADERS)
                if not account.admin and not (
                    path in {"/", "/account", "/activate", "/logout", "/stats", "/stats.csv",
                             "/conversations", "/tasks", "/ai", "/personal"}
                    or re.fullmatch(r"/(?:tasks|conversations)/[0-9]+", path)
                    or path.startswith(("/ai/", "/personal/"))
                ):
                    return _deny()
                request.state.account = account
                with account_scope(account):
                    response = await call_next(request)
                response.headers["Cache-Control"] = "no-store"
                return response
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    def login_page(request: Request, target: str, error: str = "", status: int = 200):
        csrf = challenges.csrf(request)
        token = csrf or secrets.token_urlsafe(32)
        response = templates.TemplateResponse(request, "login.html", {
            "login_page": True, "login_error": error, "login_next": _destination(target),
            "login_csrf": token, "signup": request.scope["path"] == "/register",
        }, status_code=status, headers=_HEADERS)
        if not csrf:
            challenges.issue(response, token)
        return response

    @app.get("/login")
    async def show_login(request: Request):
        try:
            query = _fields(request.scope["query_string"], limit=1024, allowed={"next"})
        except ValueError:
            return _deny(400)
        return login_page(request, query.get("next", ""))

    @app.post("/login")
    async def authenticate(request: Request):
        try:
            fields = await _form(request, {"username", "password", "next", "csrf_token"})
        except ValueError:
            return _deny(400)
        csrf = challenges.csrf(request)
        if not csrf or not secrets.compare_digest(fields["csrf_token"].encode(), csrf.encode()):
            return _deny()

        # Bound bcrypt work before yielding. Registration cannot exhaust the login budget.
        if limited(attempts):
            return login_page(request, fields["next"], "Thử lại sau một phút.", 429)
        password = fields["password"].encode()
        account_id = 1
        target = _destination(fields["next"])
        if accounts:
            account = await run_in_threadpool(
                accounts.authenticate, fields["username"], password, password_hash.encode()
            )
            valid = account is not None
            if account:
                account_id = account.id
                if not account.active:
                    target = "/activate"
                elif not account.admin and (target.startswith("/evals") or not account.telegram_id):
                    target = "/account"
        else:
            valid_user = secrets.compare_digest(fields["username"].encode(), user.encode())
            valid_password = 0 < len(password) <= 72 and await run_in_threadpool(
                bcrypt.checkpw, password, password_hash.encode()
            )
            valid = valid_user and valid_password
        if not valid:
            return login_page(request, fields["next"], "Sai tên đăng nhập hoặc mật khẩu.", 401)
        # The challenge may have expired or been consumed while bcrypt was running.
        if not secrets.compare_digest(challenges.csrf(request), csrf):
            return _deny()
        response = RedirectResponse(target, 303, headers=_HEADERS)
        challenges.revoke(request, response)
        sessions.issue(response, secrets.token_urlsafe(32), account_id)
        return response

    @app.post("/logout")
    async def logout(request: Request):
        try:
            fields = await _form(request, {"csrf_token"})
        except ValueError:
            return _deny(400)
        if not secrets.compare_digest(fields["csrf_token"].encode(),
                                      request.state.logout_csrf.encode()):
            return _deny()
        response = RedirectResponse("/login", 303, headers=_HEADERS)
        sessions.revoke(request, response)
        return response

    if not accounts:
        return

    from laplace.viewer.members import register_members

    register_members(app, templates, accounts, sessions.invalidate)

    @app.get("/register")
    async def registration_page(request: Request):
        return login_page(request, "/activate")

    @app.post("/register")
    async def signup(request: Request):
        try:
            fields = await _form(request, {"csrf_token", "username", "email", "password"})
        except ValueError:
            return _deny(400)
        csrf = challenges.csrf(request)
        if not csrf or not secrets.compare_digest(fields["csrf_token"].encode(), csrf.encode()):
            return _deny()
        if limited(registrations):
            return login_page(request, "", "Thử lại sau một phút.", 429)
        try:
            account = await run_in_threadpool(
                accounts.register, fields["username"], fields["email"], fields["password"]
            )
        except ValueError as exc:
            return login_page(request, "", str(exc), 400)
        if not secrets.compare_digest(challenges.csrf(request), csrf):
            return _deny()
        response = RedirectResponse("/activate", 303, headers=_HEADERS)
        challenges.revoke(request, response)
        sessions.issue(response, secrets.token_urlsafe(32), account.id)
        return response
