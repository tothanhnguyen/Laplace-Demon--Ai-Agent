"""Real on-disk credential boundaries for account-enabled deployments."""

import json
import os
import stat
import time
from pathlib import Path

import pytest

from laplace.accounts import Account, account_directory
from laplace.config import Settings
from laplace.llm.base import get_provider
from laplace.llm.chatgpt_auth import ChatGPTError, ChatGPTStore
from laplace.settings_store import SettingsStore, SettingsStoreError
from laplace.vault import migrate_admin


@pytest.fixture
def key_file(tmp_path, monkeypatch):
    root = tmp_path / "accounts"
    root.mkdir(mode=0o700)
    key = root / "vault.key"
    key.write_bytes(os.urandom(32))
    key.chmod(0o600)
    monkeypatch.setenv("LAPLACE_ACCOUNTS_DIR", str(root))
    return key


def _stores(uid=2):
    member = Account(uid, f"user{uid}", f"{uid}@test.example", False, True, 1000 + uid)
    ai = SettingsStore.for_agent(account_directory("ai", member))
    directory = account_directory("chatgpt", member)
    return ai, ChatGPTStore(directory), Path(directory) / "sessions.json"


def _save(ai):
    ai.save_llm(revision=ai.snapshot()["revision"], provider="openai", model="gpt-4o",
                api_key="private-api-key")


def test_roundtrip_does_not_disclose_credentials(key_file, caplog):
    ai, auth, path = _stores()
    _save(ai)
    first = ai.path.read_bytes()
    _save(ai)
    assert first != ai.path.read_bytes()
    _, binding = auth.begin()
    for file in (ai.path, path):
        assert stat.S_IMODE(file.stat().st_mode) == 0o600
    restarted, oauth, _ = _stores()
    loaded = restarted.agent_settings(Settings(_env_file=None))
    assert loaded.openai_api_key == "private-api-key"
    assert restarted.llm_secrets() == ("private-api-key",)
    assert not oauth.accounts()
    public = repr(loaded) + loaded.model_dump_json() + str(restarted.snapshot()) + caplog.text
    disk = first + ai.path.read_bytes() + path.read_bytes()
    for secret in (binding, "private-api-key", "LAPLACE_OPENAI_API_KEY", "verifier"):
        assert secret not in public and secret.encode() not in disk
    assert key_file.read_bytes() not in disk


@pytest.mark.parametrize("damage", ["swap", "tamper", "plaintext"])
def test_invalid_records_fail_closed_even_on_write(key_file, damage):
    ai, auth, path = _stores()
    _save(ai)
    auth.begin()
    if damage == "swap":
        other, other_auth, other_path = _stores(3)
        _save(other)
        other_auth.begin()
        ai.path.write_bytes(other.path.read_bytes())
        path.write_bytes(other_path.read_bytes())
    elif damage == "tamper":
        for file in (ai.path, path):
            data = file.read_bytes()
            file.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
    else:
        ai.path.write_text("LAPLACE_LLM_PROVIDER=openai\nLAPLACE_OPENAI_API_KEY=private-key\n")
        path.write_text('{"host":"private-host","pending":{},"accounts":{}}')
    before = ai.path.read_bytes(), path.read_bytes()
    with pytest.raises(SettingsStoreError) as error:
        ai.agent_settings(Settings(_env_file=None))
    assert error.value.code == "io" and "private" not in str(error.value)
    with pytest.raises(SettingsStoreError):
        ai.save_llm(revision="0" * 64, provider="openai", model="gpt-4o", api_key="new")
    with pytest.raises(ChatGPTError, match="^storage_error$"):
        auth.begin()
    assert (ai.path.read_bytes(), path.read_bytes()) == before


@pytest.mark.parametrize("problem", ["missing", "permissions", "size", "symlink"])
def test_unsafe_key_cannot_create_plaintext_files(key_file, problem):
    ai, auth, path = _stores()
    if problem == "missing":
        key_file.unlink()
    elif problem == "permissions":
        key_file.chmod(0o644)
    elif problem == "size":
        key_file.write_bytes(os.urandom(16))
    else:
        target = key_file.rename(key_file.with_suffix(".other"))
        key_file.symlink_to(target)
    with pytest.raises(SettingsStoreError):
        _save(ai)
    with pytest.raises(ChatGPTError, match="^storage_error$"):
        auth.begin()
    assert not list(ai.path.parent.iterdir())
    assert {file.name for file in path.parent.iterdir()} == {".lock"}


def test_plan_only_has_no_api_or_mock_fallback(key_file):
    ai, _, _ = _stores()
    base = Settings(_env_file=None, llm_provider="openai", llm_model="gpt-4o",
                    openai_api_key="shared", gemini_api_key="shared", router9_api_key="shared")
    assert ai.snapshot()["provider"] == ""
    with pytest.raises(SettingsStoreError):
        ai.agent_settings(base)
    ai.save_chatgpt(revision=ai.snapshot()["revision"], account="a" * 32, owner=1002,
                    model="plan-only")
    plan = ai.agent_settings(base)
    assert (plan.chatgpt_owner, plan.chatgpt_model) == (1002, "plan-only")
    assert plan.llm_provider == plan.llm_model == ""
    assert plan.openai_api_key == plan.gemini_api_key == plan.router9_api_key == ""
    with pytest.raises(ValueError):
        get_provider(settings=plan)
    ai.save_chatgpt(revision=ai.snapshot()["revision"], account="", owner=0, model="")
    with pytest.raises(SettingsStoreError):
        ai.agent_settings(base)


def test_offline_migration_only_touches_admin_credentials(key_file, tmp_path, monkeypatch):
    ai, oauth = tmp_path / "ai", tmp_path / "oauth"
    for directory in (ai, oauth):
        directory.mkdir(mode=0o700)
    monkeypatch.setenv("LAPLACE_AI_CONFIG_DIR", str(ai))
    monkeypatch.setenv("LAPLACE_CHATGPT_DIR", str(oauth))
    main = SettingsStore(tmp_path / ".env", environ={})
    _save(main)
    original = main.path.read_bytes()
    assert b"private-api-key" in original
    member, _, _ = _stores()
    member.path.write_bytes(original)
    admin = SettingsStore.for_agent(ai)
    admin.path.write_bytes(original)
    path = oauth / "sessions.json"
    account = "b" * 32
    session = {"access": "private-access", "refresh": "private-refresh",
               "refresh_at": time.time() + 3600}
    path.write_text(json.dumps({"host": "private-host", "pending": {},
                                "accounts": {account: {"session": session}}}))
    path.chmod(0o600)
    auth = ChatGPTStore(str(oauth))
    with pytest.raises(ChatGPTError, match="^storage_error$"):
        auth.accounts()
    with pytest.raises(SettingsStoreError):
        admin.snapshot()
    migrate_admin()
    migrated = admin.path.read_bytes(), path.read_bytes()
    assert all(b"private-" not in record for record in migrated)
    migrate_admin()
    assert (admin.path.read_bytes(), path.read_bytes()) == migrated
    assert main.path.read_bytes() == member.path.read_bytes() == original
    assert admin.llm_secrets() == ("private-api-key",)
    auth.rename(account, "Personal")
    assert auth.access_token(account) == "private-access"
    assert b"private-" not in path.read_bytes()
