"""Exercise the real PKCE exchange, JWT verification and on-disk session lifecycle offline."""

import base64
import hashlib
import stat
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qsl, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from laplace.llm import chatgpt_auth as auth
from laplace.llm.chatgpt_auth import ChatGPTError, ChatGPTStore

ISSUER = "https://auth.openai.com"
RESOURCE = "https://api.openai.com/v1"
CALLBACK = "http://127.0.0.1:18453/auth/callback"
SCOPES = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
CLIENT = "oaiapp_first"


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


class OpenAI:
    def __init__(self, key):
        self.key = key
        self.requests = []
        self.tokens = {
            "token_type": "Bearer", "access_token": "secret-access",
            "refresh_token": "secret-refresh", "expires_in": 3600, "scope": SCOPES,
        }
        self.failure = None
        self.claims = {}

    def prepare(self, store, account="", client_id=CLIENT):
        url, binding = store.begin(account)
        assert url.startswith(ISSUER + "/api/accounts/authorize?")
        query = dict(parse_qsl(urlsplit(url).query))
        return query, self.authorize(query, account, client_id), binding

    def authorize(self, query, account="", client_id=CLIENT):
        claims = {
            "aud": client_id, "iss": ISSUER, "exp": int(time.time()) + 300,
            "sub": "private-subject", "nonce": query["nonce"], "email": "private@example.test",
        }
        self.tokens["id_token"] = jwt.encode(
            claims | self.claims, self.key, algorithm="RS256", headers={"kid": "test"},
        )
        params = {"code": "private-code", "state": query["state"], "iss": ISSUER}
        if not account:
            params["client_id"] = client_id
        return params

    def connect(self, store, **kwargs):
        _, params, binding = self.prepare(store, **kwargs)
        return store.finish(params, binding)

    def send(self, request):
        self.requests.append(request)
        if self.failure:
            if isinstance(self.failure, Exception):
                raise self.failure
            return self.failure
        if request.url == ISSUER + "/api/accounts/oauth/token":
            assert request.method == "POST"
            assert request.headers["content-type"] == "application/x-www-form-urlencoded"
            return httpx.Response(200, json=self.tokens)
        if request.url == ISSUER + "/api/accounts/oauth/revoke":
            assert request.method == "POST"
            return httpx.Response(200)
        assert request.method == "GET" and request.url == RESOURCE + "/models"
        return httpx.Response(200, json={"models": [
            {"visibility": "list", "slug": "second", "display_name": "Second"},
            {"visibility": "hide", "slug": "hidden", "display_name": "Hidden"},
            {"visibility": "list", "slug": "first", "display_name": "First"},
        ]})

    @property
    def form(self):
        return dict(parse_qsl(self.requests[-1].content.decode()))


@pytest.fixture
def remote(monkeypatch, signing_key):
    remote = OpenAI(signing_key)
    public = jwt.algorithms.RSAAlgorithm.to_jwk(signing_key.public_key(), as_dict=True)

    def jwks(client):
        assert client.uri == ISSUER + "/.well-known/jwks.json"
        return {"keys": [public | {"kid": "test", "use": "sig", "alg": "RS256"}]}

    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", jwks)
    monkeypatch.setattr(httpx.Client, "send", lambda _, request, **kw: remote.send(request))
    return remote


@pytest.fixture
def store(tmp_path):
    return ChatGPTStore(str(tmp_path / "auth"))


def test_pkce_protected_restart_and_visible_models(store, remote, tmp_path, caplog):
    query, params, binding = remote.prepare(store)
    assert query["client_id"] == "dynamic_agent_client"
    assert query["agent_name_hint"] == "Laplace's Demon"
    assert query["ext_agent_host_id"].startswith("urn:uuid:")
    assert query["redirect_uri"] == CALLBACK and query["response_type"] == "code"
    assert query["resource"] == RESOURCE and query["scope"] == SCOPES
    assert query["code_challenge_method"] == "S256" and binding not in query.values()
    assert len({query["nonce"], query["state"], binding}) == 3
    directory = tmp_path / "auth"
    restarted = ChatGPTStore(str(directory))
    account = restarted.finish(params, binding)
    form = remote.form
    verifier = form.pop("code_verifier")
    assert form == {
        "grant_type": "authorization_code", "code": params["code"], "client_id": CLIENT,
        "redirect_uri": CALLBACK, "resource": RESOURCE,
    }
    digest = hashlib.sha256(verifier.encode()).digest()
    assert base64.urlsafe_b64encode(digest).rstrip(b"=").decode() == query["code_challenge"]
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in directory.iterdir())
    assert store.accounts() == [{"id": account, "label": "ChatGPT #1", "connected": True}]
    assert list(store.models(account).items()) == [("second", "Second"), ("first", "First")]
    assert remote.requests[-1].headers["Authorization"] == "Bearer secret-access"
    for secret in ("secret-", "private-", "private@", CLIENT, verifier, binding):
        assert secret not in caplog.text + str(store.accounts())


def test_state_bound_single_use_expiry_and_denial(store, remote, monkeypatch):
    q1, params, binding = remote.prepare(store)
    q2, second, other = remote.prepare(store)
    for key in ("nonce", "state", "code_challenge"):
        assert q1[key] != q2[key]
    for invalid in (other, "", "café"):
        with pytest.raises(ChatGPTError, match="invalid_state"):
            store.finish(params, invalid)
    with pytest.raises(ChatGPTError, match="invalid_state"):
        store.finish(params | {"state": "wrong"}, binding)
    with pytest.raises(ChatGPTError, match="access_denied"):
        store.finish(params | {"error": "access_denied"}, binding)
    with pytest.raises(ChatGPTError, match="invalid_state"):
        store.finish(params, binding)
    later = time.time() + 601
    monkeypatch.setattr(auth.time, "time", lambda: later)
    with pytest.raises(ChatGPTError, match="invalid_state"):
        store.finish(second, other)
    assert not remote.requests


@pytest.mark.parametrize("client", [None, "dynamic_agent_client", ""])
def test_requires_issued_client_id(store, remote, client):
    _, params, binding = remote.prepare(store)
    if client is None:
        del params["client_id"]
    else:
        params["client_id"] = client
    with pytest.raises(ChatGPTError, match="invalid_client"):
        store.finish(params, binding)
    assert not remote.requests


@pytest.mark.parametrize("claims", [
    {"iss": "https://other.example"}, {"aud": "wrong"}, {"exp": 0},
    {"nonce": "wrong"}, {"sub": ""}, {"azp": "wrong"},
])
def test_oidc_claims_required(store, remote, claims):
    remote.claims = claims
    with pytest.raises(ChatGPTError, match="invalid_identity"):
        remote.connect(store)
    assert not store.accounts()


def test_rejects_tampered_signature_and_replay(store, remote):
    _, params, binding = remote.prepare(store)
    header, payload, signature = remote.tokens["id_token"].split(".")
    first = "A" if signature[0] != "A" else "B"
    remote.tokens["id_token"] = f"{header}.{payload}.{first}{signature[1:]}"
    with pytest.raises(ChatGPTError, match="invalid_identity"):
        store.finish(params, binding)
    with pytest.raises(ChatGPTError, match="invalid_state"):
        store.finish(params, binding)
    assert not store.accounts() and len(remote.requests) == 1


def test_registrations_are_distinct_and_reauth_is_pinned(store, remote):
    first = remote.connect(store)
    remote.tokens["access_token"] = "other-access"
    second = remote.connect(store, client_id="oaiapp_second")
    assert first != second and len({item["label"] for item in store.accounts()}) == 2
    query, params, binding = remote.prepare(store, first)
    assert query["client_id"] == CLIENT
    assert not {"agent_name_hint", "id_token_hint", "prompt"}.intersection(query)
    with pytest.raises(ChatGPTError, match="invalid_client"):
        store.finish(params | {"client_id": "oaiapp_second"}, binding)
    remote.claims = {"sub": "another-person"}
    with pytest.raises(ChatGPTError, match="invalid_identity"):
        remote.connect(store, account=first)
    assert store.access_token(first) == "secret-access"
    assert store.access_token(second) == "other-access"
    remote.claims.clear()
    assert remote.connect(store, account=first) == first
    assert remote.form["client_id"] == CLIENT


def test_grant_not_callback_controls_plan_consent(store, remote):
    remote.tokens["scope"] = "openid offline_access resource.invoke"
    _, params, binding = remote.prepare(store)
    with pytest.raises(ChatGPTError, match="missing_scope"):
        store.finish(params | {"scope": SCOPES}, binding)
    entry, = store.accounts()
    assert not entry["connected"]
    with pytest.raises(ChatGPTError, match="not_connected"):
        store.access_token(entry["id"])
    remote.tokens["scope"] = SCOPES
    query, params, binding = remote.prepare(store, entry["id"])
    assert query["prompt"] == "consent" and query["scope"] == SCOPES
    assert store.finish(params, binding) == entry["id"]


def test_refresh_serialized_and_logout_revokes_latest(store, remote, tmp_path):
    remote.tokens["expires_in"] = 1
    initial, params, binding = remote.prepare(store)
    account = store.finish(params, binding)
    remote.tokens.update(access_token="rotated", refresh_token="replacement", expires_in=3600)
    del remote.tokens["scope"]  # An omitted refresh scope retains the previous grant.
    other = ChatGPTStore(str(tmp_path / "auth"))
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda s: s.access_token(account), (store, other)))
    assert results == ["rotated", "rotated"] and len(remote.requests) == 2
    assert remote.form == {
        "client_id": CLIENT, "grant_type": "refresh_token", "refresh_token": "secret-refresh",
        "resource": RESOURCE,
    }
    _, stale, cookie = remote.prepare(store, account)
    assert other.logout(account)
    assert remote.form == {
        "token": "replacement", "token_type_hint": "refresh_token", "client_id": CLIENT,
    }
    with pytest.raises(ChatGPTError, match="invalid_state"):
        store.finish(stale, cookie)
    with pytest.raises(ChatGPTError, match="not_connected"):
        store.access_token(account)
    assert not store.accounts()[0]["connected"]
    query, _, _ = remote.prepare(store, account)
    assert query["ext_agent_host_id"] == initial["ext_agent_host_id"]
    assert query["client_id"] == CLIENT
    assert "replacement" not in (tmp_path / "auth" / "sessions.json").read_text()


def test_network_failure_preserves_session_terminal_refresh_clears_it(store, remote):
    remote.tokens["expires_in"] = 1
    account = remote.connect(store)
    remote.failure = httpx.ConnectError("secret-refresh")
    with pytest.raises(ChatGPTError, match="^unavailable$"):
        store.access_token(account)
    assert store.accounts()[0]["connected"]
    remote.failure = httpx.Response(400, json={"error": {"code": "refresh_token_reused"}})
    with pytest.raises(ChatGPTError, match="not_connected"):
        store.access_token(account)
    assert not store.accounts()[0]["connected"]


def test_failed_revoke_retries_then_clears_locally(store, remote, monkeypatch):
    account = remote.connect(store)
    delays = []
    monkeypatch.setattr(auth.time, "sleep", delays.append)
    remote.failure = httpx.Response(503, text="secret-access")
    with pytest.raises(ChatGPTError, match="^models_unavailable$"):
        store.models(account)
    assert not store.logout(account)
    assert len(delays) == 1 and delays[0] > 0
    assert not store.accounts()[0]["connected"]


def test_unsafe_storage_and_interrupted_save(store, remote, tmp_path, monkeypatch):
    account = remote.connect(store)
    path = tmp_path / "auth" / "sessions.json"
    path.chmod(0o644)
    with pytest.raises(ChatGPTError, match="storage_error"):
        store.access_token(account)
    path.chmod(0o600)

    def interrupt(*args):
        raise OSError("sensitive path")

    monkeypatch.setattr(auth.os, "replace", interrupt)
    with pytest.raises(ChatGPTError, match="^storage_error$"):
        store.begin(account)
    assert store.access_token(account) == "secret-access"
    assert {p.name for p in path.parent.iterdir()} == {"sessions.json", ".lock"}
