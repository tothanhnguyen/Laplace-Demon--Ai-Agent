"""Sign in with ChatGPT for one self-hosted agent, shared by viewer and bot."""

import base64
import fcntl
import hashlib
import json
import os
import secrets
import stat
import tempfile
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlencode

import httpx
import jwt

from laplace import vault
from laplace.accounts import configured

# Production OpenID discovery endpoints, never supplied by the callback or token.
_ISSUER = "https://auth.openai.com"
_AUTHORIZE = _ISSUER + "/api/accounts/authorize"
_TOKEN = _ISSUER + "/api/accounts/oauth/token"
_REVOKE = _ISSUER + "/api/accounts/oauth/revoke"
_JWKS = _ISSUER + "/.well-known/jwks.json"
_RESOURCE = "https://api.openai.com/v1"
_REDIRECT = "http://127.0.0.1:18453/auth/callback"
_DYNAMIC = "dynamic_agent_client"
_SCOPE = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
_REQUIRED = {"openid", "offline_access", "resource.invoke", "chatgpt.tokens.use.direct"}
_TERMINAL = {
    "invalid_grant", "invalid_refresh_token", "token_expired", "refresh_token_expired",
    "refresh_token_invalidated", "refresh_token_reused",
}


class ChatGPTError(Exception):
    """Only stable local codes may cross the credential boundary."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def callback_query(url: str) -> str:
    """Accept only the literal redirect URI issued by begin(). Never visit the URL."""
    target, _, query = url.strip().partition("?")
    if (target != _REDIRECT or not query or "#" in query or not query.isascii()
            or not query.isprintable() or " " in query):
        raise ChatGPTError("invalid_callback")
    return query


def _identity(token: str, client_id: str, nonce: str) -> str:
    try:
        key = jwt.PyJWKClient(_JWKS, timeout=5).get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token, key.key, algorithms=["RS256"], audience=client_id, issuer=_ISSUER,
            options={"require": ["iss", "aud", "exp", "nonce", "sub"]},
        )
        if (claims["iss"] == _ISSUER and claims["nonce"] == nonce
                and claims.get("azp", client_id) == client_id
                and isinstance(claims["sub"], str) and claims["sub"].strip()):
            return claims["sub"]
    except jwt.exceptions.PyJWKClientConnectionError:
        raise ChatGPTError("unavailable") from None
    except (jwt.PyJWTError, ValueError, KeyError, TypeError, OverflowError):
        pass
    raise ChatGPTError("invalid_identity")


def _exchange(client_id: str, *, timeout: float = 10, **form: str) -> dict:
    if timeout <= 0:
        raise ChatGPTError("unavailable")
    try:
        response = httpx.post(
            _TOKEN, data={"client_id": client_id, "resource": _RESOURCE, **form}, timeout=timeout,
        )
        result = response.json()
        if response.status_code == 200 and isinstance(result, dict):
            return result
        if response.status_code in (400, 401) and isinstance(result, dict):
            error = result.get("error")
            if isinstance(error, dict):
                error = error.get("code")
            if error == "invalid_client":
                raise ChatGPTError("invalid_client")
            if isinstance(error, str) and error in _TERMINAL:
                raise ChatGPTError("invalid_grant")
    except (httpx.HTTPError, ValueError):
        pass
    raise ChatGPTError("unavailable")


def _session(result: dict, previous_scope: str = "") -> dict:
    scope = result.get("scope", previous_scope)
    if not isinstance(scope, str) or not _REQUIRED.issubset(scope.split()):
        raise ChatGPTError("missing_scope")
    access, refresh = result.get("access_token"), result.get("refresh_token")
    lifetime = result.get("expires_in")
    if (not isinstance(access, str) or not access.isascii() or not access.isprintable()
            or not access or " " in access or not isinstance(refresh, str) or not refresh.strip()
            or type(lifetime) is not int or lifetime <= 0
            or str(result.get("token_type")).lower() != "bearer"):
        raise ChatGPTError("unavailable")
    expires = time.time() + lifetime
    earliest = result.get("earliest_refresh_at")
    refresh_at = expires - 60
    if isinstance(earliest, (int, float)):
        refresh_at = min(expires, max(refresh_at, earliest))
    return {
        "access": access, "refresh": refresh, "scope": scope,
        "refresh_at": refresh_at, "expires_at": expires,
    }


def _revoke(client_id: str, token: str) -> bool:
    data = {"client_id": client_id, "token": token, "token_type_hint": "refresh_token"}
    for delay in (0, 0.25):
        if delay:
            time.sleep(delay)
        try:
            response = httpx.post(_REVOKE, data=data, timeout=5)
            if response.status_code < 500:
                return response.status_code == 200
        except (httpx.HTTPError, ValueError):
            pass
    return False


class ChatGPTStore:
    """All state changes, including rotating refresh and logout, share one flock."""

    def __init__(self, directory: str):
        if not directory:
            raise ChatGPTError("storage_error")
        self._dir = Path(directory)
        self._path = self._dir / "sessions.json"

    @contextmanager
    def _locked(self, deadline: float | None = None) -> Iterator[dict]:
        try:
            self._dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            info = self._dir.lstat()
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o700):
                raise ChatGPTError("storage_error")
            flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW
            with os.fdopen(os.open(self._dir / ".lock", flags, 0o600), "r+") as lock:
                if deadline is None:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                else:
                    while True:
                        try:
                            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            break
                        except BlockingIOError:
                            left = deadline - time.monotonic()
                            if left <= 0:
                                raise ChatGPTError("unavailable") from None
                            time.sleep(min(left, 0.05))
                try:
                    fd = os.open(self._path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                except FileNotFoundError:
                    state = {"host": uuid.uuid4().urn, "accounts": {}, "pending": {}}
                else:
                    with os.fdopen(fd, "rb") as file:
                        info = os.fstat(fd)
                        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                                or stat.S_IMODE(info.st_mode) != 0o600):
                            raise ChatGPTError("storage_error")
                        data = file.read()
                        if configured():
                            data = vault.decrypt(self._path, data)
                        state = json.loads(data)
                yield state
        except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
            raise ChatGPTError("storage_error") from None

    def _save(self, state: dict) -> None:
        # Never lock the replaced inode: concurrent processes must see the new token.
        data = json.dumps(state).encode()
        if configured():
            data = vault.encrypt(self._path, data)
        fd, path = tempfile.mkstemp(dir=self._dir)
        try:
            with os.fdopen(fd, "wb") as file:
                file.write(data)
                file.flush()
                os.fsync(fd)
            os.replace(path, self._path)
        finally:
            Path(path).unlink(missing_ok=True)

    def accounts(self) -> list[dict]:
        with self._locked() as state:
            return [
                {"id": key, "label": entry.get("label") or f"ChatGPT #{i}",
                 "connected": "session" in entry}
                for i, (key, entry) in enumerate(state["accounts"].items(), start=1)
            ]

    def rename(self, account: str, label: str) -> None:
        label = label.strip()
        if len(label) > 48 or not label.isprintable():
            raise ChatGPTError("invalid_label")
        with self._locked() as state:
            if account not in state["accounts"]:
                raise ChatGPTError("not_connected")
            for i, (key, entry) in enumerate(state["accounts"].items(), start=1):
                name = entry.get("label") or f"ChatGPT #{i}"
                if key != account and label.casefold() == name.casefold():
                    raise ChatGPTError("invalid_label")
            state["accounts"][account]["label"] = label
            self._save(state)

    def begin(self, account: str = "") -> tuple[str, str]:
        with self._locked() as state:
            entry = state["accounts"].get(account)
            if account and not entry:
                raise ChatGPTError("not_connected")
            binding, nonce, csrf = (secrets.token_urlsafe(32) for _ in range(3))
            verifier = secrets.token_urlsafe(64)
            digest = hashlib.sha256(verifier.encode()).digest()
            params = {
                "client_id": entry["client_id"] if entry else _DYNAMIC,
                "ext_agent_host_id": state["host"], "response_type": "code",
                "redirect_uri": _REDIRECT, "resource": _RESOURCE, "scope": _SCOPE,
                "state": csrf, "nonce": nonce, "code_challenge_method": "S256",
                "code_challenge": base64.urlsafe_b64encode(digest).rstrip(b"=").decode(),
            }
            # Retain no ID token: OpenAI can show its account chooser on reauthorization.
            if not entry:
                params["agent_name_hint"] = "Laplace's Demon"
            elif entry.get("needs_consent"):
                params["prompt"] = "consent"
            now = time.time()
            state["pending"] = {
                k: v for k, v in state["pending"].items() if v["expires"] > now
            }
            state["pending"][csrf] = {
                "account": account, "binding": binding, "nonce": nonce, "verifier": verifier,
                "expires": now + 600,
            }
            self._save(state)
            return _AUTHORIZE + "?" + urlencode(params), binding

    def finish(self, params: dict[str, str], binding: str) -> str:
        with self._locked() as state:
            csrf = params.get("state", "")
            attempt = state["pending"].get(csrf)
            if (not attempt or not binding or not binding.isascii()
                    or not secrets.compare_digest(binding, attempt["binding"])):
                raise ChatGPTError("invalid_state")
            del state["pending"][csrf]
            self._save(state)  # Consume even on denial, bad code, or interrupted exchange.
            if attempt["expires"] <= time.time() or params.get("iss", _ISSUER) != _ISSUER:
                raise ChatGPTError("invalid_state")
            if "error" in params:
                raise ChatGPTError("access_denied")
            if not params.get("code"):
                raise ChatGPTError("invalid_grant")
            accounts = state["accounts"]
            account = attempt["account"]
            expected = accounts[account]["client_id"] if account else ""
            client_id = params.get("client_id", expected)
            if (not client_id.strip() or client_id == _DYNAMIC
                    or (expected and client_id != expected)):
                raise ChatGPTError("invalid_client")
            result = _exchange(
                client_id, grant_type="authorization_code", code=params["code"],
                code_verifier=attempt["verifier"], redirect_uri=_REDIRECT,
            )
            subject = _identity(result.get("id_token", ""), client_id, attempt["nonce"])
            if not account:
                account = next((key for key, entry in accounts.items()
                                if entry["client_id"] == client_id), uuid.uuid4().hex)
            if account in accounts and accounts[account]["subject"] != subject:
                raise ChatGPTError("invalid_identity")
            entry = {"client_id": client_id, "subject": subject}
            if account in accounts and accounts[account].get("label"):
                entry["label"] = accounts[account]["label"]
            accounts[account] = entry
            self._update_session(state, entry, result)
            return account

    def _update_session(self, state: dict, entry: dict, result: dict) -> None:
        try:
            entry["session"] = _session(result, entry.get("session", {}).get("scope", ""))
        except ChatGPTError as exc:
            if exc.code == "missing_scope":
                entry.pop("session", None)
                entry["needs_consent"] = True
                self._save(state)
            raise
        self._save(state)

    def access_token(self, account: str, *, timeout: float = 10) -> str:
        deadline = time.monotonic() + min(timeout, 10)
        with self._locked(deadline) as state:
            entry = state["accounts"].get(account)
            if not entry or "session" not in entry:
                raise ChatGPTError("not_connected")
            session = entry["session"]
            if time.time() >= session["refresh_at"]:
                try:
                    result = _exchange(
                        entry["client_id"], grant_type="refresh_token",
                        refresh_token=session["refresh"], timeout=deadline - time.monotonic(),
                    )
                except ChatGPTError as exc:
                    if exc.code != "invalid_grant":
                        raise
                    del entry["session"]
                    self._save(state)
                    raise ChatGPTError("not_connected") from None
                self._update_session(state, entry, result)
            return entry["session"]["access"]

    def models(self, account: str) -> dict[str, str]:
        token = self.access_token(account)
        try:
            response = httpx.get(
                _RESOURCE + "/models", headers={"Authorization": f"Bearer {token}"}, timeout=10,
            )
            if response.status_code == 200:
                return {
                    m["slug"]: m["display_name"] for m in response.json()["models"]
                    if m.get("visibility") == "list" and isinstance(m.get("slug"), str)
                    and m["slug"] and isinstance(m.get("display_name"), str) and m["display_name"]
                }
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            pass
        raise ChatGPTError("models_unavailable")

    def logout(self, account: str) -> bool:
        """Always clear local credentials; False means revocation was not confirmed."""
        with self._locked() as state:
            entry = state["accounts"].get(account)
            if not entry:
                raise ChatGPTError("not_connected")
            session = entry.pop("session", None)
            confirmed = not session or _revoke(entry["client_id"], session["refresh"])
            state["pending"] = {
                k: v for k, v in state["pending"].items() if v["account"] != account
            }
            self._save(state)
            return confirmed
