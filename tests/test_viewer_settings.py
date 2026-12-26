"""Local Settings persistence and browser-facing credential/security boundaries."""

from html.parser import HTMLParser
from urllib.parse import urlencode

import pytest
from dotenv import dotenv_values
from fastapi import FastAPI
from fastapi.testclient import TestClient

from laplace.llm.presets import PRESETS
from laplace.settings_store import SettingsStore
from laplace.viewer import common
from laplace.viewer.app import create_app
from laplace.viewer.settings_routes import register

KEY = "fake-key-A&'quoted-987654321"
TOKEN = "123456789:fake-telegram-token_987654321"
NEW_KEY = "new-fake-key-secret-1122334455"
NEW_TOKEN = "987654321:new-fake-telegram-token_112233"


class Page(HTMLParser):
    """Read browser form defaults without relying on template formatting."""

    def __init__(self, text):
        super().__init__()
        self.forms = {}
        self.passwords = []
        self.options = {}
        self._form = None
        self._select = None
        self.feed(text)

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        if tag == "form":
            self._form = self.forms.setdefault(attrs["action"], {})
        elif tag == "input":
            if attrs.get("type") == "password":
                self.passwords.append(attrs)
            if self._form is not None and "name" in attrs:
                self._form[attrs["name"]] = attrs.get("value", "")
        elif tag == "select":
            self._select = attrs["name"]
            self.options[self._select] = []
        elif tag == "option" and self._select:
            value = attrs.get("value", "")
            self.options[self._select].append(value)
            if self._form is not None and (
                self._select not in self._form or "selected" in attrs
            ):
                self._form[self._select] = value

    def handle_endtag(self, tag):
        if tag == "form":
            self._form = None
        elif tag == "select":
            self._select = None


@pytest.fixture
def settings_file(tmp_path):
    path = tmp_path / ".env"
    path.write_text(
        "# unrelated value must survive\nLAPLACE_TIMEZONE='UTC'\n"
        "LAPLACE_LLM_PROVIDER='openai'\nLAPLACE_LLM_MODEL='gpt-4o'\n",
        encoding="utf-8",
    )
    store = SettingsStore(path, environ={})
    store.save_llm(
        revision=store.snapshot()["revision"], provider="openai", model="gpt-4o", api_key=KEY,
    )
    store.save_telegram(revision=store.snapshot()["revision"], token=TOKEN)
    return path


@pytest.fixture
def make_client(settings_file, monkeypatch):
    monkeypatch.setattr(common, "configured_secrets", lambda: ())

    def build(*, host="127.0.0.1", base_url="http://127.0.0.1:8787", environ=None):
        app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
        templates = common.build_templates()
        templates.env.globals["settings_enabled"] = True
        store = SettingsStore(settings_file, environ={} if environ is None else environ)
        register(app, templates, store)
        return TestClient(app, base_url=base_url, client=(host, 44000))

    return build


@pytest.fixture
def client(make_client):
    return make_client()


def form(client, action="/settings/llm", **query):
    response = client.get("/settings", params=query)
    assert response.status_code == 200
    return Page(response.text).forms[action]


def assert_private(response):
    assert response.headers["cache-control"] == "no-store"
    for secret in (KEY, TOKEN, NEW_KEY, NEW_TOKEN):
        assert secret not in response.text
        assert secret not in response.headers.get("location", "")
    if "text/html" in response.headers.get("content-type", ""):
        assert all(not password.get("value") for password in Page(response.text).passwords)


def test_settings_are_absent_by_default(monkeypatch):
    from laplace.viewer import app as viewer_app

    monkeypatch.setattr(viewer_app, "get_engine", lambda: None)
    monkeypatch.setattr(common, "configured_secrets", lambda: ())
    viewer = TestClient(create_app())
    assert viewer.get("/settings").status_code == 404
    assert viewer.post("/settings/llm", data={"api_key": NEW_KEY}).status_code == 404
    assert viewer.post("/settings/telegram", data={"token": NEW_TOKEN}).status_code == 404


def test_posts_persist_independently_and_blank_secrets_retain(client, settings_file, caplog):
    initial = dotenv_values(settings_file)
    fields = form(client)
    fields.update(model="gpt-4o-mini", api_key=NEW_KEY)
    result = client.post("/settings/llm", data=fields, follow_redirects=False)
    assert result.status_code == 303
    assert result.headers["location"] == "/settings?status=llm_saved"
    assert_private(result)
    values = dotenv_values(settings_file)
    assert values["LAPLACE_OPENAI_API_KEY"] == NEW_KEY
    assert values["LAPLACE_LLM_MODEL"] == "gpt-4o-mini"
    assert values["LAPLACE_TELEGRAM_BOT_TOKEN"] == TOKEN
    assert values["LAPLACE_TIMEZONE"] == initial["LAPLACE_TIMEZONE"]

    result = client.post("/settings/llm", data=form(client), follow_redirects=False)
    assert result.status_code == 303
    assert dotenv_values(settings_file)["LAPLACE_OPENAI_API_KEY"] == NEW_KEY
    telegram = form(client, "/settings/telegram")
    telegram["token"] = NEW_TOKEN
    result = client.post("/settings/telegram", data=telegram, follow_redirects=False)
    assert result.headers["location"] == "/settings?status=telegram_saved"
    assert_private(result)
    values = dotenv_values(settings_file)
    assert values["LAPLACE_TELEGRAM_BOT_TOKEN"] == NEW_TOKEN
    assert values["LAPLACE_OPENAI_API_KEY"] == NEW_KEY
    result = client.post(
        "/settings/telegram", data=form(client, "/settings/telegram"), follow_redirects=False,
    )
    assert result.status_code == 303
    assert dotenv_values(settings_file)["LAPLACE_TELEGRAM_BOT_TOKEN"] == NEW_TOKEN
    assert_private(client.get(result.headers["location"]))
    for secret in (KEY, TOKEN, NEW_KEY, NEW_TOKEN):
        assert secret not in caplog.text


def test_provider_chooser_resets_model_and_real_save_uses_selected_provider(client, settings_file):
    original = form(client)
    assert original["model"] == "gpt-4o"
    page = client.get("/settings", params={"provider": "gemini"})
    assert_private(page)
    parsed = Page(page.text)
    fields = parsed.forms["/settings/llm"]
    assert fields["provider"] == "gemini"
    assert fields["model"] == PRESETS["gemini"].default_model
    assert set(parsed.options["model"]) == set(PRESETS["gemini"].pricing)
    fields["api_key"] = NEW_KEY
    result = client.post("/settings/llm", data=fields, follow_redirects=False)
    assert result.status_code == 303
    values = dotenv_values(settings_file)
    assert values["LAPLACE_LLM_PROVIDER"] == "gemini"
    assert values["LAPLACE_LLM_MODEL"] == PRESETS["gemini"].default_model
    assert values["LAPLACE_GEMINI_API_KEY"] == NEW_KEY
    assert values["LAPLACE_OPENAI_API_KEY"] == KEY
    same_provider = form(client, provider="openai")
    assert same_provider["model"] == PRESETS["openai"].default_model


def test_mock_save_clears_shared_model_without_erasing_credentials(client, settings_file):
    result = client.post(
        "/settings/llm", data=form(client, provider="mock"), follow_redirects=False,
    )
    assert result.status_code == 303
    values = dotenv_values(settings_file)
    assert values["LAPLACE_LLM_PROVIDER"] == "mock"
    assert not values.get("LAPLACE_LLM_MODEL")
    assert values["LAPLACE_OPENAI_API_KEY"] == KEY
    assert values["LAPLACE_TELEGRAM_BOT_TOKEN"] == TOKEN
    assert_private(client.get(result.headers["location"]))


@pytest.mark.parametrize("method", ["get", "post"])
@pytest.mark.parametrize("headers", [
    {"host": "[::1]suffix:8787"},
    {"host": "[::1]:0"},
    {"host": "::1"},
    {"host": "localhost:8787"},
    {"host": "evil.example:8787"},
    {"host": "127.0.0.1:bad"},
    {"host": "127.0.0.1:"},
    {"host": "127.0.0.1:65536"},
    {"host": "127.0.0.1:8787@evil.example"},
    {"origin": "https://127.0.0.1:8787"},
    {"origin": "http://127.0.0.1:8788"},
    {"origin": "http://[::1]:8787"},
    {"origin": "null"},
    {"origin": "http://127.0.0.1:8787/"},
    {"referer": "http://evil.example/settings"},
    {"referer": "http://127.0.0.1:8788/settings"},
    {"referer": "https://127.0.0.1:8787/settings"},
    [("host", "127.0.0.1:8787"), ("host", "evil.example")],
    [("origin", "http://127.0.0.1:8787"), ("origin", "http://evil.example")],
])
def test_client_security_headers_reject_without_writing(client, settings_file, method, headers):
    before = settings_file.read_bytes()
    fields = form(client)
    fields["api_key"] = NEW_KEY
    response = (
        client.get("/settings", headers=headers) if method == "get" else
        client.post("/settings/llm", data=fields, headers=headers, follow_redirects=False)
    )
    assert response.status_code == 403
    assert_private(response)
    assert settings_file.read_bytes() == before


@pytest.mark.parametrize("host", ["192.0.2.10", "::ffff:192.0.2.10", "testclient"])
def test_forwarded_headers_cannot_make_remote_client_local(make_client, settings_file, host):
    client = make_client(host=host)
    before = settings_file.read_bytes()
    headers = {"x-forwarded-for": "127.0.0.1", "x-forwarded-host": "127.0.0.1:8787"}
    for response in (
        client.get("/settings", headers=headers),
        client.post("/settings/telegram", data={"token": NEW_TOKEN}, headers=headers),
    ):
        assert response.status_code == 403
        assert_private(response)
    assert settings_file.read_bytes() == before


@pytest.mark.parametrize("base_url,host", [
    ("http://127.0.0.1:8787", "127.0.0.1"),
    ("http://[::1]:8787", "::1"),
    ("http://127.0.0.1", "127.0.0.1"),
])
def test_matching_origin_and_referer_allow_real_posts(make_client, settings_file, base_url, host):
    client = make_client(base_url=base_url, host=host)
    fields = form(client, "/settings/telegram")
    fields["token"] = NEW_TOKEN
    result = client.post("/settings/telegram", data=fields, headers={
        "origin": base_url, "referer": base_url + "/settings?status=telegram_saved",
        "x-forwarded-for": "192.0.2.10",  # ignored, not used as identity
    }, follow_redirects=False)
    assert result.status_code == 303
    assert_private(result)
    assert dotenv_values(settings_file)["LAPLACE_TELEGRAM_BOT_TOKEN"] == NEW_TOKEN


@pytest.mark.parametrize("action", ["/settings/llm", "/settings/telegram"])
@pytest.mark.parametrize("csrf", ["", "wrong-token", "không-hợp-lệ"])
def test_required_csrf_rejects_both_writes(client, settings_file, action, csrf):
    fields = form(client, action)
    fields["csrf_token"] = csrf
    before = settings_file.read_bytes()
    response = client.post(action, data=fields, follow_redirects=False)
    assert response.status_code == 403
    assert_private(response)
    assert settings_file.read_bytes() == before


def test_csrf_token_from_another_app_is_rejected(client, make_client, settings_file):
    fields = form(make_client(), "/settings/telegram")
    fields["token"] = NEW_TOKEN
    before = settings_file.read_bytes()
    response = client.post("/settings/telegram", data=fields, follow_redirects=False)
    assert response.status_code == 403
    assert_private(response)
    assert settings_file.read_bytes() == before


@pytest.mark.parametrize("change", ["missing", "duplicate", "unknown", "invalid_utf8", "large"])
def test_malformed_or_unbounded_forms_fail_safely(client, settings_file, change):
    fields = form(client)
    fields["api_key"] = NEW_KEY
    if change == "missing":
        del fields["csrf_token"]
    body = urlencode(fields).encode()
    if change == "duplicate":
        body += b"&api_key=duplicate-secret"
    elif change == "unknown":
        body += b"&env_path=unsupported-secret"
    elif change == "invalid_utf8":
        body = b"api_key=%FF"
    elif change == "large":
        body = b"api_key=" + b"x" * 16_384
    before = settings_file.read_bytes()
    response = client.post("/settings/llm", content=body, headers={
        "content-type": "application/x-www-form-urlencoded",
    }, follow_redirects=False)
    assert response.status_code == 400
    assert_private(response)
    assert "duplicate-secret" not in response.text and "unsupported-secret" not in response.text
    assert settings_file.read_bytes() == before


def test_json_and_query_credentials_are_not_accepted(client, settings_file):
    before = settings_file.read_bytes()
    for response in (
        client.post("/settings/llm", json={"api_key": NEW_KEY}),
        client.post("/settings/telegram?token=unsupported-secret", data=form(
            client, "/settings/telegram",
        )),
        client.get("/settings?api_key=unsupported-secret"),
        client.get("/settings?provider=unknown-secret"),
        client.get("/settings?status=unknown-secret"),
        client.get("/settings?provider=mock&provider=openai"),
    ):
        assert response.status_code == 400
        assert_private(response)
        assert "unsupported-secret" not in response.text
        assert "unknown-secret" not in response.text
    assert settings_file.read_bytes() == before


def test_invalid_secret_and_model_errors_redirect_only_to_safe_status(
    client, settings_file, caplog,
):
    before = settings_file.read_bytes()
    for overrides in (
        {"api_key": NEW_KEY + "\nLAPLACE_OTHER=injected"},
        {"model": "unknown-model-" + NEW_KEY, "api_key": NEW_KEY},
        {"provider": NEW_KEY, "api_key": NEW_KEY},
    ):
        fields = form(client)
        fields.update(overrides)
        response = client.post("/settings/llm", data=fields, follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == "/settings?status=invalid"
        assert_private(response)
        assert_private(client.get(response.headers["location"]))
        assert settings_file.read_bytes() == before
    assert NEW_KEY not in caplog.text


def test_stale_form_preserves_external_changes(client, settings_file):
    fields = form(client)
    fields["api_key"] = NEW_KEY
    settings_file.write_text(settings_file.read_text() + "# external edit\n")
    before = settings_file.read_bytes()
    response = client.post("/settings/llm", data=fields, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/settings?status=stale"
    assert_private(response)
    assert_private(client.get(response.headers["location"]))
    assert settings_file.read_bytes() == before


def test_environment_overrides_block_only_the_affected_form(make_client, settings_file):
    client = make_client(environ={"LAPLACE_OPENAI_API_KEY": NEW_KEY})
    before = settings_file.read_bytes()
    fields = form(client)
    fields["api_key"] = "replacement-key"
    response = client.post("/settings/llm", data=fields, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/settings?status=overridden"
    assert_private(client.get(response.headers["location"]))
    assert settings_file.read_bytes() == before
    telegram = form(client, "/settings/telegram")
    telegram["token"] = NEW_TOKEN
    response = client.post("/settings/telegram", data=telegram, follow_redirects=False)
    assert response.status_code == 303
    assert dotenv_values(settings_file)["LAPLACE_TELEGRAM_BOT_TOKEN"] == NEW_TOKEN


def test_ambiguous_file_errors_and_unknown_saved_provider_do_not_expose_credentials(
    client, settings_file, caplog,
):
    with settings_file.open("a") as stream:
        stream.write("LAPLACE_LLM_PROVIDER='" + NEW_KEY + "'\n")
    response = client.get("/settings")
    assert response.status_code == 503
    assert_private(response)
    settings_file.write_text("LAPLACE_LLM_PROVIDER='" + NEW_KEY + "'\n")
    response = client.get("/settings")
    assert response.status_code == 200
    assert_private(response)
    assert NEW_KEY not in caplog.text


def test_unsupported_settings_methods_and_paths_are_not_cacheable(client):
    for response in (
        client.put("/settings", content=NEW_KEY),
        client.get("/settings/not-a-route"),
    ):
        assert response.status_code in {404, 405}
        assert_private(response)
