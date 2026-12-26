"""HTTPS dashboard login, including the proxy boundary and server-side session lifetime."""

import re
from urllib.parse import parse_qs, urlencode, urlsplit

import bcrypt
import pytest
from fastapi.testclient import TestClient

from laplace.config import Settings
from laplace.db import init_db, reset_engine_for_tests
from laplace.viewer import login
from laplace.viewer.app import create_app

ORIGIN = "https://dashboard.example.test"
PROXY = "isolated-test-proxy-secret-1234567890"
GET = {"X-Laplace-Admin": PROXY}
POST = {**GET, "Origin": ORIGIN}
USER = "owner"
PASSWORD = "dashboard-test-only"


@pytest.fixture
def configured(monkeypatch, tmp_path):
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    password_hash = bcrypt.hashpw(PASSWORD.encode(), bcrypt.gensalt(rounds=4)).decode()
    monkeypatch.setenv("LAPLACE_DASHBOARD_AUTH", "1")
    monkeypatch.setenv("LAPLACE_DASHBOARD_USER", USER)
    monkeypatch.setenv("LAPLACE_DASHBOARD_HASH", password_hash)
    monkeypatch.setenv("LAPLACE_AI_PROXY_TOKEN", PROXY)
    monkeypatch.setenv("LAPLACE_AI_ORIGIN", ORIGIN)
    monkeypatch.setenv("LAPLACE_AI_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("LAPLACE_CHATGPT_DIR", str(tmp_path / "plan"))
    (tmp_path / "agent.env").write_text("LAPLACE_LLM_PROVIDER=openai\n")
    reset_engine_for_tests("sqlite:///:memory:")
    try:
        init_db()
        yield password_hash
    finally:
        reset_engine_for_tests(None)


@pytest.fixture
def client(configured):
    with TestClient(create_app(), base_url=ORIGIN, follow_redirects=False) as browser:
        yield browser


def _field(page, name):
    return re.search(rf'name="{name}"\s+value="([^"]+)"', page.text)[1]


def _form(client, next_path="/tasks"):
    page = client.get("/login", headers=GET, params={"next": next_path})
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    assert 'action="/logout"' not in page.text and 'action="/login"' in page.text
    return {
        "username": USER, "password": PASSWORD, "next": _field(page, "next"),
        "csrf_token": _field(page, "csrf_token"),
    }


def _signin(client, target="/tasks"):
    form = _form(client, target)
    response = client.post("/login", headers=POST, data=form)
    assert response.status_code == 303 and response.headers["location"] == target
    assert response.headers["cache-control"] == "no-store"
    assert login._LOGIN_COOKIE not in client.cookies
    return response


@pytest.mark.parametrize(("name", "invalid"), [
    ("LAPLACE_DASHBOARD_AUTH", "yes"), ("LAPLACE_DASHBOARD_USER", "   "),
    ("LAPLACE_DASHBOARD_HASH", "not-a-hash"), ("LAPLACE_DASHBOARD_HASH", "$2b$12$" + "a" * 53),
    ("LAPLACE_AI_ORIGIN", "http://dashboard.example.test"),
    ("LAPLACE_AI_ORIGIN", "https://bad..example.test"), ("LAPLACE_AI_PROXY_TOKEN", "short"),
])
def test_invalid_config_fails_closed(configured, monkeypatch, name, invalid):
    monkeypatch.setenv(name, invalid)
    with pytest.raises(ValueError, match=name):
        create_app()
    if name != "LAPLACE_DASHBOARD_AUTH":
        monkeypatch.delenv(name)
        with pytest.raises(ValueError, match=name):
            create_app()


def test_local_viewer_remains_opt_in(configured, monkeypatch):
    monkeypatch.delenv("LAPLACE_DASHBOARD_AUTH")
    with TestClient(create_app()) as client:
        page = client.get("/tasks")
        assert page.status_code == 200 and 'action="/logout"' not in page.text
        assert client.get("/login").status_code == 404
        assert client.post("/logout").status_code == 404


def test_all_routes_require_proxy_then_session(client):
    for path in ("/login", "/tasks", "/ai"):
        for headers in ({}, {**GET, "Host": "other.test"}, {"X-Laplace-Admin": "wrong"},
                        list(GET.items()) * 2):
            denied = client.get(path, headers=headers)
            assert denied.status_code == 403 and denied.headers["cache-control"] == "no-store"
            assert not denied.cookies
    for path in ("/", "/tasks", "/tasks/7", "/stats", "/stats.csv", "/evals", "/evals/run.csv",
                 "/conversations", "/ai", "/ai/openai/helper", "/ai/openai/return", "/unknown"):
        page = client.get(path, headers=GET, auth=(USER, PASSWORD))
        assert page.status_code == 303 and "www-authenticate" not in page.headers
        assert urlsplit(page.headers["location"]).path == "/login"
    page = client.get("/conversations?code=private", headers=GET)
    assert parse_qs(urlsplit(page.headers["location"]).query) == {"next": ["/conversations"]}
    for method, path in (("POST", "/ai"), ("POST", "/ai/openai/start"), ("POST", "/logout"),
                         ("DELETE", "/tasks"), ("PUT", "/login")):
        assert client.request(method, path, headers=POST).status_code == 403


def test_login_requires_origin_strict_form_and_same_browser_challenge(client):
    form = _form(client)
    for headers in (GET, {"Origin": ORIGIN}, {**POST, "Origin": "https://other.test"},
                    [*POST.items(), ("Origin", ORIGIN)]):
        assert client.post("/login", headers=headers, data=form).status_code == 403
    assert client.post("/login", headers=POST, json=form).status_code == 400
    assert client.post("/login?next=/ai", headers=POST, data=form).status_code == 400
    assert client.post("/login", headers=POST, data={**form, "extra": ""}).status_code == 400
    headers = {**POST, "Content-Type": "application/x-www-form-urlencoded"}
    duplicate = urlencode(form) + "&username=owner"
    assert client.post("/login", headers=headers, content=duplicate).status_code == 400
    client.cookies.clear()
    assert client.post("/login", headers=POST, data=form).status_code == 403
    assert _form(client)["csrf_token"] != form["csrf_token"]
    assert client.post("/login", headers=POST, data=form).status_code == 403


def test_generic_errors_and_global_throttle(client, configured, caplog):
    form = _form(client)
    for index in range(login._ATTEMPTS_PER_MINUTE):
        wrong = {"username": "unknown"} if index % 2 else {"password": "wrong-password"}
        result = client.post("/login", headers=POST, data={**form, **wrong})
        assert result.status_code == 401 and "www-authenticate" not in result.headers
        assert "Sai tên đăng nhập hoặc mật khẩu." in result.text
        assert login._SESSION_COOKIE not in client.cookies
        for secret in (configured, PROXY, PASSWORD, "wrong-password"):
            assert secret not in result.text and secret not in caplog.text
    client.cookies.clear()
    assert client.post("/login", headers=POST, data=_form(client)).status_code == 429


@pytest.mark.parametrize("target", ["//evil.test", "/\\evil.test", "https://evil.test", "/login",
                                    "/%2f%2fevil.test", "/tasks\r\nX-Bad: yes"])
def test_return_location_validated_on_both_get_and_post(client, target):
    form = _form(client, target)
    assert form["next"] == "/tasks"
    response = client.post("/login", headers=POST, data={**form, "next": target})
    assert response.status_code == 303 and response.headers["location"] == "/tasks"


def test_secure_session_and_logout_invalidate_replayed_cookies(client):
    first = client.get("/login", headers=GET)
    preauth = dict(client.cookies)
    form = _form(client, "/stats")
    signed_in = _signin(client, "/stats")
    session = dict(client.cookies)
    assert preauth[login._LOGIN_COOKIE] != session[login._SESSION_COOKIE]
    for response, name in ((first, login._LOGIN_COOKIE), (signed_in, login._SESSION_COOKIE)):
        cookie = next(c for c in response.headers.get_list("set-cookie") if c.startswith(name))
        assert name.startswith("__Host-") and "domain=" not in cookie.lower()
        assert all(part in cookie.lower() for part in ("secure", "httponly", "samesite=lax",
                                                       "path=/", "max-age="))
    assert client.get("/stats").status_code == 403
    assert client.post("/ai", headers=GET).status_code == 403
    for path in ("/stats", "/tasks", "/stats.csv", "/ai/openai/helper"):
        page = client.get(path, headers=GET)
        assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    page = client.get("/tasks", headers=GET)
    assert 'action="/logout"' in page.text
    logout = {"csrf_token": _field(page, "csrf_token")}
    assert client.post("/logout", headers=GET, data=logout).status_code == 403
    assert client.post("/logout", headers=POST, data={"csrf_token": ""}).status_code == 403
    assert client.post("/logout", headers=POST, data={**logout, "x": ""}).status_code == 400
    response = client.post("/logout", headers=POST, data=logout)
    assert response.status_code == 303 and response.headers["location"] == "/login"
    assert response.headers["cache-control"] == "no-store" and not client.cookies
    client.cookies.update(session)
    assert client.get("/stats", headers=GET).status_code == 303
    client.cookies.update(preauth)
    assert client.post("/login", headers=POST, data=form).status_code == 403


def test_expiry_eviction_and_logout_token_isolation(configured, monkeypatch):
    monkeypatch.setattr(login, "_MAX_SESSIONS", 2)
    now = login.monotonic()
    monkeypatch.setattr(login, "monotonic", lambda: now)
    with TestClient(create_app(), base_url=ORIGIN, follow_redirects=False) as client:
        form = _form(client)
        now += login._LOGIN_TTL
        assert client.post("/login", headers=POST, data=form).status_code == 403
        _signin(client)
        first = dict(client.cookies)
        token = _field(client.get("/tasks", headers=GET), "csrf_token")
        client.cookies.clear()
        _signin(client)
        assert client.post("/logout", headers=POST, data={"csrf_token": token}).status_code == 403
        client.cookies.clear()
        _signin(client)
        latest = dict(client.cookies)
        client.cookies.clear()
        client.cookies.update(first)
        assert client.get("/tasks", headers=GET).status_code == 303
        client.cookies.update(latest)
        assert client.get("/tasks", headers=GET).status_code == 200
        now += login._SESSION_TTL
        assert client.get("/tasks", headers=GET).status_code == 303


def test_personal_pairing_and_digest_require_owner_and_session(configured, tmp_path, monkeypatch):
    from laplace.personal.store import Store, config

    directory = str(tmp_path / "private")
    monkeypatch.setenv("LAPLACE_PERSONAL_DIR", directory)
    with TestClient(create_app(), base_url=ORIGIN, follow_redirects=False) as browser:
        assert browser.get("/personal", headers=GET).headers["location"].startswith("/login?")
        _signin(browser, "/personal")
        page = browser.get("/personal", headers=GET)
        form = {"revision": "0", "csrf_token": _field(page, "csrf_token")}
        bad = browser.post("/personal/pair", headers=POST, data={**form, "csrf_token": "bad"})
        assert bad.status_code == 403
        pair = browser.post("/personal/pair", headers=POST, data=form)
        assert pair.headers["cache-control"] == "no-store"
        code = re.search(r"/pair ([\w-]+)", pair.text)[1]
        assert code not in browser.get("/personal", headers=GET).text
        store = Store(directory)
        assert store.pair(1234, code)
        policy = {**form, "revision": "1", "digest": "on"}
        response = browser.post("/personal/policy", headers=POST, data=policy)
        assert response.status_code == 303
        with store.transaction(read=True) as db:
            assert config(db)["digest"] == 1
        assert browser.get("/personal/google/callback", headers=GET).status_code == 404
