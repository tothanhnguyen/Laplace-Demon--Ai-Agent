"""Agent management is unavailable without explicit proxy authentication."""

import json
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from laplace.config import Settings
from laplace.db import init_db, reset_engine_for_tests, session_scope
from laplace.llm.base import get_provider
from laplace.llm.chatgpt_auth import ChatGPTStore
from laplace.models import LLMCall, User
from laplace.services.chat import _agent_provider
from laplace.viewer.app import create_app
from laplace.viewer.chatgpt import _activity

ORIGIN = "https://laplace.example.test"
PROXY = "proxy-for-isolated-test-only-1234567890"
AUTH = {"X-Laplace-Admin": PROXY, "Origin": ORIGIN}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    monkeypatch.setenv("LAPLACE_AI_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("LAPLACE_CHATGPT_DIR", str(tmp_path / "plan"))
    monkeypatch.setenv("LAPLACE_AI_ORIGIN", ORIGIN)
    monkeypatch.setenv("LAPLACE_AI_PROXY_TOKEN", PROXY)
    (tmp_path / "agent.env").write_text(
        "LAPLACE_LLM_PROVIDER=openai\nLAPLACE_OPENAI_API_KEY=old-test-credential\n"
        "LAPLACE_LLM_MODEL=gpt-4o-mini\n"
    )
    reset_engine_for_tests("sqlite:///:memory:")
    try:
        init_db()
        with TestClient(create_app(), base_url=ORIGIN) as browser:
            yield browser
    finally:
        reset_engine_for_tests(None)


def _form(client):
    page = client.get("/ai?provider=router9", headers=AUTH)
    assert page.status_code == 200 and "no-store" in page.headers["cache-control"]
    assert "old-test-credential" not in page.text and PROXY not in page.text
    return {
        **dict(re.findall(r'name="(revision|csrf_token)" value="([^"]+)"', page.text)),
        "provider": "router9", "model": "cx/gpt-5.6-sol", "api_key": "new-test-credential",
        "max_completion_tokens": "725", "monthly_token_target": "75000",
    }


def test_proxy_origin_and_csrf_all_required(client, monkeypatch):
    assert client.get("/settings", headers=AUTH).status_code == 404
    assert client.get("/ai").status_code == 403
    form = _form(client)
    for headers in ({"Origin": ORIGIN}, {"X-Laplace-Admin": PROXY},
                    {**AUTH, "Origin": "https://elsewhere.test"}, {**AUTH, "Host": "wrong.test"}):
        assert client.post("/ai", data=form, headers=headers).status_code == 403
    assert client.post("/ai", headers=AUTH, data={**form, "csrf_token": "x"}).status_code == 403
    assert Settings().for_agent().llm_model == "gpt-4o-mini"
    monkeypatch.delenv("LAPLACE_AI_PROXY_TOKEN")
    assert TestClient(create_app()).get("/ai", headers=AUTH).status_code == 404


def test_save_is_atomic_and_next_inference_uses_new_model(client):
    form = _form(client)
    for change in ({"model": "gpt-4o"}, {"max_completion_tokens": "8193"},
                   {"monthly_token_target": "-1"}, {"api_key": ""}):
        client.post("/ai", headers=AUTH, data={**form, **change})
        assert Settings().for_agent().llm_model == "gpt-4o-mini"
    page = client.post("/ai", headers=AUTH, data=form)
    assert page.status_code == 200 and "new-test-credential" not in page.text
    assert "75.000" in page.text
    assert get_provider().model == form["model"]
    assert Settings().for_agent().llm_max_completion_tokens == 725
    stale = client.post("/ai", headers=AUTH, data={**form, "max_completion_tokens": "12"})
    assert stale.url.params["status"] == "stale"
    assert Settings().for_agent().llm_max_completion_tokens == 725
    client.post("/ai", headers=AUTH, data={
        **_form(client), "api_key": "", "model": "cx/gpt-5.5", "monthly_token_target": "",
    })
    assert get_provider().model == "cx/gpt-5.5"


def test_month_totals_include_taskless_chat_but_not_previous_month(client):
    with session_scope() as session:
        base = dict(provider="openai", model="gpt-4o-mini", purpose="agent_action")
        session.add_all([
            LLMCall(**base, created_at=datetime(2001, 1, 1), prompt_tokens=9000),
            LLMCall(**base, accounting_status="settled", prompt_tokens=1111, completion_tokens=19,
                    accounting_detail=json.dumps({"token_limit": 5500, "tokens_remaining": 1900})),
            LLMCall(**base, accounting_status="unknown"),
        ])
    text = client.get("/ai", headers=AUTH).text
    assert "1.130 token" in text and "1.900 / 5.500" in text
    assert "Chưa tính 1 lượt" in text


def test_oauth_requires_proxy_same_browser_and_single_use(client):
    page = client.get("/ai?provider=openai", headers=AUTH)
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text)[1]
    form = {"csrf_token": csrf, "account": ""}
    endpoint = "/ai/openai/start"
    assert client.post(endpoint, data=form).status_code == 403
    assert client.post(endpoint, data={**form, "csrf_token": "x"}, headers=AUTH).status_code == 403
    start = client.post(endpoint, data=form, headers=AUTH, follow_redirects=False)
    url = urlsplit(start.headers["location"])
    assert url.hostname == "auth.openai.com"
    assert "HttpOnly" in start.headers["set-cookie"] and "Secure" in start.headers["set-cookie"]
    state = parse_qs(url.query)["state"][0]
    assert client.get("/ai/openai/return", headers=AUTH).status_code == 200
    callback = {"callback": f"error=access_denied&state={state}", "csrf_token": csrf}
    endpoint = "/ai/openai/finish"
    cookies = dict(client.cookies)
    client.cookies.clear()
    assert client.post(endpoint, data=callback, headers=AUTH).status_code == 403
    client.cookies.update(cookies)
    assert client.post(endpoint, data=callback, headers=AUTH).url.params["oauth"] == "access_denied"
    assert client.post(endpoint, data=callback, headers=AUTH).url.params["oauth"] == "invalid_state"


def test_plan_routes_only_approved_private_chat_and_can_be_disabled(client, monkeypatch):
    account = "b" * 32
    monkeypatch.setattr(ChatGPTStore, "accounts", lambda self: [
        {"id": account, "label": "ChatGPT #1", "connected": True},
    ])
    monkeypatch.setattr(ChatGPTStore, "models", lambda self, key: {"plan-model": "My model"})
    with session_scope() as db:
        db.add(User(id=22, telegram_user_id=456789))
    page = client.get("/ai?provider=openai", headers=AUTH)
    assert "My model" in page.text and "456789" not in page.text
    data = dict(re.findall(r'name="(revision|csrf_token)" value="([^"]+)"', page.text))
    payload = {**data, "account": account, "model": "plan-model", "user": "22"}
    endpoint = "/ai/openai/apply"
    for change in ({"user": "99"}, {"model": "not-available"}):
        reply = client.post(endpoint, headers=AUTH, data={**payload, **change})
        assert reply.url.params["oauth"] == "invalid"
        assert not Settings().for_agent().chatgpt_account
    page = client.post(endpoint, headers=AUTH, data=payload)
    assert page.url.params["oauth"] == "applied"
    settings = Settings().for_agent()
    assert _agent_provider(settings, 456789, "telegram", True, 456789).model == "plan-model"
    assert _agent_provider(settings, 456789, "telegram", False, -1).name == "openai"
    assert _agent_provider(settings, 456789, "telegram", True, 1).name == "openai"
    assert _agent_provider(settings, 456788, "telegram", True, 456788).name == "openai"
    assert _agent_provider(settings, 456789, "cli", True, None).name == "openai"
    data = dict(re.findall(r'name="(revision|csrf_token)" value="([^"]+)"', page.text))
    assert _agent_provider(settings, 0, "cli", True, None).name == "openai"
    page = client.post("/ai/openai/default", headers=AUTH, data={**payload, **data})
    assert page.url.params["oauth"] == "default"
    settings = Settings().for_agent()
    assert _agent_provider(settings, 0, "cli", True, None).model == "plan-model"
    assert _agent_provider(settings, 456789, "telegram", False, -123).model == "plan-model"
    assert _agent_provider(settings, 456788, "telegram", False, -123).name == "openai"
    assert _agent_provider(settings, 456789, "telegram", True, 456788).name == "openai"
    assert _agent_provider(settings, 0, "telegram", True, None).name == "openai"
    stale = client.post("/ai/openai/disable", headers=AUTH, data=data)
    assert stale.url.params["oauth"] == "stale"
    data = dict(re.findall(r'name="(revision|csrf_token)" value="([^"]+)"', page.text))
    client.post("/ai/openai/disable", headers=AUTH, data=data)
    assert not Settings().for_agent().chatgpt_account
    assert get_provider().model == "gpt-4o-mini"


def test_windows_do_not_mix_registrations_or_project_expired_limits(client):
    now = datetime(2026, 9, 1, tzinfo=UTC)
    with session_scope() as db:
        for account, hours in (("a", 1), ("a", 8), ("a", 169), ("b", 1)):
            db.add(LLMCall(
                provider="chatgpt", model="model", purpose="agent",
                created_at=now.replace(tzinfo=None) - timedelta(hours=hours),
                accounting_status="settled", prompt_tokens=8, completion_tokens=5,
                accounting_detail=json.dumps({
                    "plan_account": account,
                    "plan_windows": {"300": [50, int(now.timestamp()) - 10],
                                     "10080": [34, int(now.timestamp()) + 3600]},
                }),
            ))
    short, week = _activity("a", now)
    assert short["tokens"] == 13 and "left" not in short
    assert week["tokens"] == 26 and week["left"] == 66 and week["calls"] == 2
