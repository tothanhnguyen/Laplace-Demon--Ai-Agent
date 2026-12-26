"""Local Settings persistence: runtime meaning, isolation and safe failures."""

import json
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from laplace.config import Settings, configured_secrets
from laplace.llm.presets import PRESETS
from laplace.settings_store import SettingsStore, SettingsStoreError


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    for key in tuple(os.environ):
        if key.upper().startswith("LAPLACE_"):
            monkeypatch.delenv(key)


@pytest.fixture
def store(tmp_path):
    return SettingsStore(tmp_path / ".env", environ={})


def _llm(store, provider="openai", model=None, api_key="local-test-key", revision=None):
    store.save_llm(
        revision=revision if revision is not None else store.snapshot()["revision"],
        provider=provider,
        model=(
            PRESETS[provider].default_model
            if model is None and provider != "mock" else model or ""
        ),
        api_key=api_key,
    )


def _telegram(store, token="local-telegram-token", revision=None):
    store.save_telegram(
        revision=revision if revision is not None else store.snapshot()["revision"], token=token,
    )


@pytest.mark.parametrize("secret", [
    "single' double\" slash\\ literal dollar$ # hash = equal",
    "\\n is literal, trailing slash\\",
    "  significant whitespace  ",
    "unicode-khóa-秘密",
])
def test_secrets_roundtrip_through_runtime_settings(store, secret):
    _llm(store, api_key=secret)
    _telegram(store, token=secret)
    runtime = Settings(_env_file=store.path)
    assert runtime.openai_api_key == secret
    assert runtime.telegram_bot_token == secret
    assert runtime.llm_provider == "openai"
    assert runtime.llm_model == PRESETS["openai"].default_model
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600


def test_preserves_comments_unrelated_values_and_line_endings(store):
    original = (
        "# user notes\r\n"
        "UNRELATED=\"preserve ${HOME} exactly\" # custom\r\n"
        "\r\nexport LAPLACE_LLM_PROVIDER = mock # provider note\r\n"
        "LAPLACE_LLM_MODEL='old-model'  # model note\r\n"
        "LAPLACE_OPENAI_API_KEY=old-key   # key note\r\n"
        "LAPLACE_TELEGRAM_BOT_TOKEN='old-token' # telegram note\r\n"
        "LAST=without-newline"
    )
    store.path.write_bytes(original.encode())
    _llm(store, api_key="new-key")
    _telegram(store, token="new-token")
    saved = store.path.read_bytes().decode()
    assert "UNRELATED=\"preserve ${HOME} exactly\" # custom\r\n" in saved
    for comment in ("# user notes\r\n", "# provider note\r\n", "# model note\r\n",
                    "# key note\r\n", "# telegram note\r\n"):
        assert comment in saved
    assert saved.endswith("LAST=without-newline")


def test_blank_retains_credentials_and_other_sections(store):
    _llm(store, api_key="retained-key")
    _telegram(store, token="retained-token")
    _llm(store, api_key="", model="gpt-4o")
    _telegram(store, token="")
    runtime = Settings(_env_file=store.path)
    assert runtime.openai_api_key == "retained-key"
    assert runtime.telegram_bot_token == "retained-token"
    assert runtime.llm_model == "gpt-4o"


def test_provider_transition_and_mock_remove_shared_model_not_keys(store):
    _llm(store, api_key="openai-key", model="gpt-4o")
    _llm(store, provider="gemini", api_key="gemini-key")
    runtime = Settings(_env_file=store.path)
    assert runtime.llm_provider == "gemini"
    assert runtime.llm_model == PRESETS["gemini"].default_model
    assert runtime.openai_api_key == "openai-key"
    _llm(store, provider="mock", api_key="")
    runtime = Settings(_env_file=store.path)
    assert runtime.llm_provider == "mock"
    assert runtime.llm_model == ""
    assert runtime.openai_api_key == "openai-key"
    assert runtime.gemini_api_key == "gemini-key"
    _llm(store, provider="openai", api_key="")
    assert Settings(_env_file=store.path).llm_model == PRESETS["openai"].default_model


def test_stale_form_cannot_clobber_other_section_or_external_edit(store):
    revision = store.snapshot()["revision"]
    _llm(store)
    first_saved = store.path.read_bytes()
    with pytest.raises(SettingsStoreError) as caught:
        _telegram(store, revision=revision)
    assert caught.value.code == "stale"
    assert store.path.read_bytes() == first_saved
    revision = store.snapshot()["revision"]
    external = first_saved + b"# externally edited\n"
    store.path.write_bytes(external)
    with pytest.raises(SettingsStoreError) as caught:
        _llm(store, revision=revision)
    assert caught.value.code == "stale"
    assert store.path.read_bytes() == external


@pytest.mark.parametrize("revision", ["", "not-a-token", "秘密", None])
def test_untrusted_revision_is_safe_and_never_writes(store, revision):
    with pytest.raises(SettingsStoreError) as caught:
        store.save_telegram(revision=revision, token="submitted-secret")
    assert caught.value.code == "stale"
    assert not store.path.exists()
    assert "submitted-secret" not in str(caught.value)


def test_store_instances_serialize_competing_stale_forms(store):
    other = SettingsStore(store.path, environ={})
    revision = store.snapshot()["revision"]
    barrier = Barrier(2)

    def save(instance, token):
        barrier.wait(timeout=5)
        try:
            _telegram(instance, token=token, revision=revision)
        except SettingsStoreError as error:
            return error.code
        return "saved"

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(save, instance, token) for instance, token in (
            (store, "first-token"), (other, "second-token"),
        )]
        results = [future.result(timeout=10) for future in futures]
    assert sorted(results) == ["saved", "stale"]
    assert Settings(_env_file=store.path).telegram_bot_token in ("first-token", "second-token")


@pytest.mark.parametrize("field", [
    "LAPLACE_LLM_PROVIDER", "LAPLACE_LLM_MODEL", "LAPLACE_LLM_MAX_COMPLETION_TOKENS",
    *(preset.env_key for preset in PRESETS.values()),
])
def test_inherited_llm_overrides_block_only_llm_section(store, field):
    environ = {field.lower(): "inherited-secret"}
    instance = SettingsStore(store.path, environ=environ)
    projection = instance.snapshot()
    assert projection["llm_overrides"] == [field]
    assert "inherited-secret" not in json.dumps(projection)
    with pytest.raises(SettingsStoreError) as caught:
        _llm(instance)
    assert caught.value.code == "overridden"
    assert not store.path.exists()
    _telegram(instance)
    assert Settings(_env_file=store.path).telegram_bot_token == "local-telegram-token"


def test_default_environment_is_live_and_empty_override_still_blocks(store, monkeypatch):
    instance = SettingsStore(store.path)
    monkeypatch.setenv("LAPLACE_TELEGRAM_BOT_TOKEN", "")
    assert instance.snapshot()["telegram_overrides"] == ["LAPLACE_TELEGRAM_BOT_TOKEN"]
    with pytest.raises(SettingsStoreError) as caught:
        _telegram(instance)
    assert caught.value.code == "overridden"
    _llm(instance)
    monkeypatch.delenv("LAPLACE_TELEGRAM_BOT_TOKEN")
    _telegram(instance)


@pytest.mark.parametrize("provider,model,key", [
    ("unknown-secret-provider", "", "secret-key"),
    ("openai", "unsupported-secret-model", "secret-key"),
    ("openai", PRESETS["gemini"].default_model, "secret-key"),
    ("openai", PRESETS["openai"].default_model, ""),
    ("mock", PRESETS["openai"].default_model, ""),
])
def test_invalid_llm_or_missing_key_never_writes(store, provider, model, key):
    with pytest.raises(SettingsStoreError) as caught:
        _llm(store, provider=provider, model=model, api_key=key)
    assert caught.value.code == "invalid"
    assert not store.path.exists()
    assert "secret" not in str(caught.value)


def test_empty_telegram_without_existing_token_is_rejected(store):
    with pytest.raises(SettingsStoreError) as caught:
        _telegram(store, token="")
    assert caught.value.code == "invalid"
    assert not store.path.exists()


@pytest.mark.parametrize("value", [
    "line\nbreak", "line\rbreak", "nul\0byte", "${HOME}", "${MISSING:-fallback}",
    "\\${HOME}", "$UNEXPANDED", "$$literal", "x" * 8193,
])
def test_rejects_injection_and_runtime_changing_interpolation(store, value):
    for save in (lambda: _llm(store, api_key=value), lambda: _telegram(store, token=value)):
        with pytest.raises(SettingsStoreError) as caught:
            save()
        assert caught.value.code == "invalid"
        assert not store.path.exists()


@pytest.mark.parametrize("content", [
    "LAPLACE_OPENAI_API_KEY='unterminated-secret\n",
    "LAPLACE_LLM_PROVIDER=mock\nLAPLACE_LLM_PROVIDER=openai\n",
    "LAPLACE_LLM_PROVIDER=mock\nlaplace_llm_provider=openai\n",
    "OTHER=one\nOTHER=two\n",
    "LAPLACE_OPENAI_API_KEY\n",
    "LAPLACE_OPENAI_API_KEY='${HOME}'\n",
    "LAPLACE_OPENAI_API_KEY=\"line\\nbreak\"\n",
    "OTHER=nul\0byte\n",
])
def test_ambiguous_or_malformed_files_require_manual_repair(store, content):
    store.path.write_text(content)
    with pytest.raises(SettingsStoreError) as caught:
        store.snapshot()
    assert caught.value.code == "invalid"
    with pytest.raises(SettingsStoreError):
        _telegram(store, revision="0" * 64)
    assert store.path.read_text() == content
    assert "unterminated-secret" not in str(caught.value)


def test_snapshot_projects_only_known_names_and_boolean_credential_presence(store):
    store.path.write_text(
        "LAPLACE_LLM_PROVIDER=unknown-canary-provider\n"
        "LAPLACE_LLM_MODEL=unknown-canary-model\n"
        "LAPLACE_OPENAI_API_KEY=file-canary-key\n"
        "LAPLACE_TELEGRAM_BOT_TOKEN=file-canary-token\n"
    )
    projection = store.snapshot()
    serialized = json.dumps(projection)
    assert "canary" not in serialized
    assert projection["provider"] == "invalid"
    assert projection["model"] == ""
    assert projection["telegram_configured"] is True
    providers = {provider["name"]: provider for provider in projection["providers"]}
    assert providers["openai"]["has_key"] is True
    assert providers["gemini"]["has_key"] is False
    assert providers["mock"]["models"] == []
    # A known provider with a bad stored model must not echo that model either.
    store.path.write_text(store.path.read_text().replace("unknown-canary-provider", "openai"))
    assert store.snapshot()["model"] == ""


@pytest.mark.parametrize("failure", ["fsync", "replace"])
def test_write_failure_preserves_old_file_cleans_temp_and_hides_os_error(
    store, monkeypatch, failure,
):
    _telegram(store, token="old-private-token")
    before = store.path.read_bytes()

    def fail(*args, **kwargs):
        raise OSError("raw-private-token and private filesystem details")

    monkeypatch.setattr("laplace.settings_store.os." + failure, fail)
    with pytest.raises(SettingsStoreError) as caught:
        _telegram(store, token="new-private-token")
    assert caught.value.code == "io"
    assert "private" not in str(caught.value)
    assert store.path.read_bytes() == before
    assert {path.name for path in store.path.parent.iterdir()} == {store.path.name}


def test_external_edit_during_write_is_detected_before_replace(store, monkeypatch):
    _telegram(store)
    real_fsync = os.fsync
    external = b"LAPLACE_TELEGRAM_BOT_TOKEN='external-token'\n# external edit\n"

    def edit_before_replace(fd):
        real_fsync(fd)
        store.path.write_bytes(external)

    monkeypatch.setattr("laplace.settings_store.os.fsync", edit_before_replace)
    with pytest.raises(SettingsStoreError) as caught:
        _telegram(store, token="replacement-token")
    assert caught.value.code == "stale"
    assert store.path.read_bytes() == external
    assert {path.name for path in store.path.parent.iterdir()} == {store.path.name}


def test_symlink_and_nonregular_targets_are_rejected(store, tmp_path):
    target = tmp_path / "private-target"
    target.write_text("LAPLACE_TELEGRAM_BOT_TOKEN=old-private-token\n")
    store.path.symlink_to(target)
    with pytest.raises(SettingsStoreError) as caught:
        store.snapshot()
    assert caught.value.code == "io"
    with pytest.raises(SettingsStoreError):
        _telegram(store, revision="0" * 64)
    assert target.read_text() == "LAPLACE_TELEGRAM_BOT_TOKEN=old-private-token\n"
    assert store.path.is_symlink()
    store.path.unlink()
    store.path.mkdir()
    with pytest.raises(SettingsStoreError) as caught:
        store.snapshot()
    assert caught.value.code == "io"


def test_bom_and_case_insensitive_managed_keys_remain_unambiguous(store):
    store.path.write_text("\ufefflaplace_telegram_bot_token='old' # retain\n")
    _telegram(store, token="new")
    assert Settings(_env_file=store.path).telegram_bot_token == "new"


def test_oversized_or_non_utf8_file_never_discloses_content(store):
    for content, expected in ((b"x" * (1024 * 1024 + 1), "invalid"), (b"\xff", "io")):
        store.path.write_bytes(content)
        with pytest.raises(SettingsStoreError) as caught:
            store.snapshot()
        assert caught.value.code == expected
        assert store.path.read_bytes() == content


@pytest.mark.parametrize("limit", [1, 8192])
def test_completion_limit_is_revisioned_and_preserved_if_omitted(store, limit):
    initial = store.snapshot()
    assert initial["max_completion_tokens"] == 2048
    store.save_llm(
        revision=initial["revision"], provider="mock", model="", api_key="",
        max_completion_tokens=limit,
    )
    saved = store.snapshot()
    assert saved["max_completion_tokens"] == limit
    assert initial["revision"] != saved["revision"]
    with pytest.raises(SettingsStoreError) as caught:
        _llm(store, revision=initial["revision"])
    assert caught.value.code == "stale"
    _llm(store)
    assert store.snapshot()["max_completion_tokens"] == limit
    assert Settings(_env_file=store.path).llm_max_completion_tokens == limit


@pytest.mark.parametrize("limit", [0, -1, 8193, True, 1.0, "2048"])
def test_invalid_completion_limit_never_writes(store, limit):
    with pytest.raises(SettingsStoreError) as caught:
        store.save_llm(
            revision=store.snapshot()["revision"], provider="mock", model="", api_key="",
            max_completion_tokens=limit,
        )
    assert caught.value.code == "invalid"
    assert not store.path.exists()


def test_agent_file_cannot_inject_runtime_settings_or_change_telegram(tmp_path, monkeypatch):
    monkeypatch.setenv("LAPLACE_AI_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("LAPLACE_LLM_PROVIDER", "openai")
    monkeypatch.setenv("LAPLACE_OPENAI_API_KEY", "process-private")
    store = SettingsStore.for_agent(tmp_path)
    store.path.write_text(
        "LAPLACE_LLM_PROVIDER=router9\n"
        "LAPLACE_ROUTER9_API_KEY=selected-private\n"
        "LAPLACE_GEMINI_API_KEY=inactive-private\n"
        "LAPLACE_ROUTER9_BASE_URL=https://untrusted.invalid/\n"
        "LAPLACE_TELEGRAM_BOT_TOKEN=injected-private\n"
        "LAPLACE_DATABASE_URL=sqlite:///untrusted.db\n"
        "LAPLACE_MAX_COST_PER_TASK=10\n"
        "LAPLACE_AI_CONFIG_DIR=/untrusted\n"
    )
    base = Settings(_env_file=None, telegram_bot_token="bot-private", llm_max_completion_tokens=5)
    active = base.for_agent()
    assert active.llm_provider == "router9"
    assert active.llm_model == PRESETS["router9"].default_model
    assert active.router9_api_key == "selected-private"
    assert active.gemini_api_key == active.openai_api_key == ""
    assert active.llm_max_completion_tokens == 2048
    assert active.router9_base_url == base.router9_base_url
    assert active.telegram_bot_token == "bot-private"
    assert active.database_url == base.database_url
    assert active.max_cost_per_task == base.max_cost_per_task
    assert active.ai_config_dir == str(tmp_path)
    assert base.llm_provider == os.environ["LAPLACE_LLM_PROVIDER"] == "openai"
    assert base.openai_api_key == "process-private"
    assert {"selected-private", "inactive-private", "process-private", "bot-private"} <= set(
        configured_secrets(base)
    )
    snapshot = store.snapshot()
    assert not snapshot["telegram_configured"]
    assert not snapshot["llm_overrides"]
    assert "-private" not in json.dumps(snapshot) + repr(active) + active.model_dump_json()
    with pytest.raises(SettingsStoreError):
        _telegram(store)
    _llm(store, provider="gemini", api_key="")
    assert base.for_agent().gemini_api_key == "inactive-private"
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600


@pytest.mark.parametrize("content", [
    None,
    "",
    "LAPLACE_LLM_PROVIDER=unknown-private\n",
    "LAPLACE_LLM_PROVIDER=openai\n",
    "LAPLACE_LLM_PROVIDER=mock\nLAPLACE_LLM_MODEL=unsupported-private\n",
    "LAPLACE_LLM_PROVIDER=mock\nLAPLACE_LLM_MAX_COMPLETION_TOKENS=8193\n",
    "LAPLACE_LLM_PROVIDER=mock\nLAPLACE_LLM_MAX_COMPLETION_TOKENS=private\n",
    "LAPLACE_LLM_PROVIDER=openai\nLAPLACE_OPENAI_API_KEY=${LAPLACE_TELEGRAM_BOT_TOKEN}\n",
])
def test_invalid_agent_file_never_falls_back_to_process_credentials(tmp_path, content):
    if content is not None:
        (tmp_path / "agent.env").write_text(content)
    settings = Settings(
        _env_file=None, ai_config_dir=str(tmp_path), llm_provider="openai",
        openai_api_key="process-private", telegram_bot_token="bot-private",
    )
    with pytest.raises(SettingsStoreError) as caught:
        settings.for_agent()
    assert "private" not in str(caught.value)
