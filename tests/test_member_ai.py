"""Two authenticated dashboards, one bot process and independent model credentials."""

import asyncio
import json
import os
import re
from dataclasses import replace
from datetime import UTC, datetime
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit

import bcrypt
import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from laplace import linking
from laplace.accounts import Accounts, account_directory, account_scope
from laplace.config import Settings, configured_secrets
from laplace.db import init_db, reset_engine_for_tests, session_scope
from laplace.llm.base import get_provider
from laplace.llm.chatgpt_auth import ChatGPTStore
from laplace.models import LLMCall, User
from laplace.services.chat import _agent_provider, handle_message
from laplace.settings_store import SettingsStore, SettingsStoreError
from laplace.viewer.ai import _usage
from laplace.viewer.app import create_app
from laplace.viewer.chatgpt import _activity, _users
from tests.test_chatgpt_auth import CALLBACK, OpenAI

ORIGIN = "https://laplace.example.test"
PROXY = "isolated-dashboard-proxy-test-12345678"
PASSWORD = "member-test-password"
KEY_PAGE = "/ai?provider=openai&method=key"


@pytest.fixture
def members(tmp_path, monkeypatch):
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    digest = bcrypt.hashpw(PASSWORD.encode(), bcrypt.gensalt(rounds=4))
    for name, value in {
        "ACCOUNTS_DIR": tmp_path, "AI_CONFIG_DIR": tmp_path / "admin-ai",
        "CHATGPT_DIR": tmp_path / "admin-plan", "AI_ORIGIN": ORIGIN,
        "AI_PROXY_TOKEN": PROXY, "DASHBOARD_AUTH": "1", "DASHBOARD_USER": "owner",
        "DASHBOARD_HASH": digest.decode(), "OPENAI_API_KEY": "host-secret",
        "LLM_PROVIDER": "openai", "ROUTER9_API_KEY": "host-router-key",
    }.items():
        monkeypatch.setenv(f"LAPLACE_{name}", str(value))
    monkeypatch.setenv("OPENAI_BASE_URL", "http://localhost:20128/v1")
    key = tmp_path / "vault.key"
    key.write_bytes(os.urandom(32))
    key.chmod(0o600)
    accounts = Accounts()
    with accounts.transaction() as db:
        db.executemany("INSERT INTO accounts(id,username,password_hash,active) VALUES(?,?,?,1)",
                       [(2, "alice", digest), (3, "boris", digest)])
    for number, telegram_id in ((2, 123456), (3, 765432)):
        code = linking.change(accounts.get(number), "pair", "0")
        assert linking.pair(telegram_id, code)
    reset_engine_for_tests("sqlite:///:memory:")
    try:
        init_db()
        yield accounts.get(2), accounts.get(3)
    finally:
        reset_engine_for_tests(None)


def _tokens(page):
    assert page.status_code == 200
    return dict(re.findall(r'name="(revision|csrf_token)" value="([^"]+)"', page.text))


@pytest.fixture
def browsers(members):
    app = create_app()
    options = dict(base_url=ORIGIN, headers={"Origin": ORIGIN, "X-Laplace-Admin": PROXY})
    with TestClient(app, **options) as alice, TestClient(app, **options) as boris:
        for client, account in zip((alice, boris), members, strict=True):
            form = _tokens(client.get("/login"))
            response = client.post("/login", data={
                **form, "username": account.username, "password": PASSWORD, "next": "/ai",
            }, follow_redirects=False)
            assert response.status_code == 303
        yield alice, boris


def test_member_keys_sessions_and_thread_context_are_isolated(members, browsers):
    alice, boris = browsers
    first = _tokens(alice.get(KEY_PAGE))
    second = _tokens(boris.get(KEY_PAGE))
    assert first["csrf_token"] != second["csrf_token"]
    data = {**first, "provider": "openai", "model": "gpt-4o-mini", "api_key": "alice-secret",
            "max_completion_tokens": "750", "monthly_token_target": "23456"}
    assert boris.post("/ai", data=data).status_code == 403
    assert alice.get("/ai?provider=router9").status_code == 400
    gateway = {**data, "provider": "router9", "model": "cx/gpt-5.5"}
    assert alice.post("/ai", data=gateway).status_code == 400
    saved = alice.post("/ai", data=data)
    assert "23.456" in saved.text and "alice-secret" not in saved.text
    assert "23.456" not in boris.get(KEY_PAGE).text
    with account_scope(members[1]):
        with pytest.raises(SettingsStoreError):
            Settings().for_agent()
        assert "Kết nối AI" in handle_message(members[1].telegram_id, None, "Xin chào").text
    assert boris.post("/ai", data={
        **data, **second, "model": "gpt-4.1", "api_key": "boris-secret",
    }).url.params["status"] == "saved"

    async def settings_for(account):
        with account_scope(account):
            return await asyncio.to_thread(Settings().for_agent)

    async def both():
        return await asyncio.gather(*(settings_for(account) for account in members))

    a, b = asyncio.run(both())
    assert (a.openai_api_key, a.llm_model) == ("alice-secret", "gpt-4o-mini")
    assert (b.openai_api_key, b.llm_model) == ("boris-secret", "gpt-4.1")
    assert not a.router9_api_key and a.ai_config_dir != b.ai_config_dir
    with account_scope(members[0]):
        assert get_provider()._base_url == "https://api.openai.com/v1"
        assert "alice-secret" in configured_secrets() and "boris-secret" not in configured_secrets()
        with pytest.raises(SettingsStoreError):
            _agent_provider(a, members[1].telegram_id, "telegram", True, None)
    with pytest.raises(SettingsStoreError):
        Settings().for_agent()


def test_quota_plan_windows_and_users_require_a_verified_owner(members):
    alice, boris = members
    now = datetime.now(UTC)
    with session_scope() as db:
        db.add_all([User(id=21, telegram_user_id=alice.telegram_id),
                    User(id=31, telegram_user_id=boris.telegram_id)])
        db.flush()
        for owner, amount in ((21, 43), (31, 65), (None, 99)):
            db.add(LLMCall(user_id=owner, provider="chatgpt", model="plan", purpose="agent",
                           created_at=now.replace(tzinfo=None), accounting_status="settled",
                           prompt_tokens=amount, accounting_detail=json.dumps({
                               "plan_account": "same-id", "tokens_remaining": amount,
                               "token_limit": 100, "plan_windows": {
                                   "300": [amount, int(now.timestamp()) + 120],
                               },
                           })))
    for account, amount in ((alice, 43), (boris, 65)):
        with account_scope(account):
            assert [u.telegram_user_id for u in _users()] == [account.telegram_id]
            usage = _usage("chatgpt", "plan")
            assert usage["inputs"] == amount and usage["quota"][0] == amount
            window = _activity("same-id", now)[0]
            assert window["tokens"] == amount and window["left"] == 100 - amount
    with account_scope(replace(alice, telegram_id=None)):
        assert not _users() and not _usage("chatgpt", "plan")["rows"]
        assert _usage("chatgpt", "plan")["quota"] is None
        assert _activity("same-id", now)[0]["calls"] == 0


def test_oauth_is_account_bound_and_plan_only_works_before_first_message(
    members, browsers, monkeypatch,
):
    alice, boris = browsers
    first, second = members
    csrf = _tokens(alice.get("/ai?provider=openai"))["csrf_token"]
    start = {"account": "", "csrf_token": csrf}
    assert boris.post("/ai/openai/start", data=start).status_code == 403
    response = alice.post("/ai/openai/start", data=start, follow_redirects=False)
    state = parse_qs(urlsplit(response.headers["location"]).query)["state"][0]
    assert alice.get("/ai/openai/return").status_code == 200
    assert boris.get("/ai/openai/return").status_code == 403
    callback = {"callback": f"state={state}&error=access_denied", "csrf_token": csrf}
    assert alice.post("/ai/openai/finish", data=callback).url.params["oauth"] == "access_denied"

    # Reuse the offline issuer and actual signed-token exchange from the OAuth tests.
    issuer = OpenAI(rsa.generate_private_key(public_exponent=65537, key_size=2048))
    public = jwt.algorithms.RSAAlgorithm.to_jwk(issuer.key.public_key(), as_dict=True)
    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", lambda self: {
        "keys": [public | {"kid": "test", "use": "sig", "alg": "RS256"}],
    })
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda self, req: issuer.send(req))
    response = alice.post("/ai/openai/start", data=start, follow_redirects=False)
    query = dict(parse_qsl(urlsplit(response.headers["location"]).query))
    params = issuer.authorize(query)
    params["code"] = "private+code/with=symbols"
    url = CALLBACK + "?" + urlencode(params)
    data = {"callback": url, "csrf_token": csrf}
    paste = "/ai/openai/paste"
    assert boris.post(paste, data=data).status_code == 403
    other_csrf = _tokens(boris.get("/ai?provider=openai"))["csrf_token"]
    boris.post("/ai/openai/start", data={**start, "csrf_token": other_csrf}, follow_redirects=False)
    other = boris.post(paste, data={**data, "csrf_token": other_csrf})
    assert other.url.params["oauth"] == "invalid_state"
    for bad in (
        url.replace("127.0.0.1", "127.0.0.1.example.org"),
        url.replace("18453", "18454"), url.replace("/auth/", "/other/"),
        url + "#fragment", url + "&code=other", url + "&state=other",
        url + "&error=denied", url + "&iss=bad", url + "&unknown=value",
        CALLBACK + "?state=missing-code", "code=private-code&state=wrong",
    ):
        error = alice.post(paste, data={**data, "callback": bad})
        assert error.url.params["oauth"] == "invalid_callback"
        assert "private" not in str(error.url) and query["state"] not in error.text
    assert not issuer.requests
    result = alice.post(paste, data=data, follow_redirects=False)
    assert result.status_code == 303 and "oauth=connected" in result.headers["location"]
    assert issuer.form["code"] == params["code"] and issuer.form["redirect_uri"] == CALLBACK
    assert "private" not in result.headers["location"] and query["state"] not in result.text
    assert alice.post(paste, data=data).url.params["oauth"] == "invalid_state"
    store = ChatGPTStore(account_directory("chatgpt", first))
    plan = store.accounts()[0]["id"]
    store.rename(plan, "Alice plan")
    with session_scope() as db:
        db.add(User(id=91, telegram_user_id=second.telegram_id, username="boris_telegram"))
    page = alice.get("/ai?provider=openai")
    assert "Alice plan" in page.text and "boris_telegram" not in page.text
    assert "Alice plan" not in boris.get(f"/ai?provider=openai&account={plan}").text
    form = {**_tokens(page), "account": plan, "model": "first", "user": "91"}
    assert alice.post("/ai/openai/apply", data=form).url.params["oauth"] == "invalid"
    form["user"] = re.search(r'<select required name="user">\s*<option value="([^"]+)"',
                             page.text)[1]
    assert alice.post("/ai/openai/apply", data=form).url.params["oauth"] == "applied"
    with account_scope(first):
        settings = Settings().for_agent()
        assert not settings.llm_provider and not settings.openai_api_key
        assert settings.chatgpt_dir == account_directory("chatgpt", first)
        assert _agent_provider(settings, first.telegram_id, "telegram", True, None).model == "first"
        with pytest.raises(SettingsStoreError):
            _agent_provider(settings, first.telegram_id, "telegram", False, -100)
    with account_scope(second):
        other = SettingsStore.for_agent(account_directory("ai", second))
        other.save_chatgpt(revision=other.snapshot()["revision"], account=plan,
                           owner=second.telegram_id, model="first")
        with pytest.raises(SettingsStoreError):
            Settings().for_agent()
