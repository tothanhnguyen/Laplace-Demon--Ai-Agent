"""Provider registry: explicit mock, missing keys, unknown models, masked display."""

import pytest

import laplace.config
from laplace.config import Settings
from laplace.llm.base import MissingAPIKeyError, get_provider, resolve_provider_config
from laplace.llm.mock import MockLLM
from laplace.llm.openai_provider import OpenAIProvider
from laplace.llm.presets import PRESETS, mask_key, missing_key_message
from laplace.settings_store import SettingsStore


def _settings(monkeypatch, **values) -> None:
    monkeypatch.setattr(laplace.config, "Settings", lambda: Settings(_env_file=None, **values))


def test_mock_is_explicit_and_unknown_provider_fails_before_network(monkeypatch) -> None:
    assert isinstance(get_provider("mock"), MockLLM)
    _settings(monkeypatch, llm_provider="mock")
    assert isinstance(get_provider(), MockLLM)
    with pytest.raises(ValueError, match="Unknown LLM provider"):
        get_provider("nope")
    with pytest.raises(ValueError, match="Unknown LLM provider"):
        resolve_provider_config("nope")


def test_missing_key_and_unsupported_model(monkeypatch) -> None:
    name = next(iter(PRESETS))
    _settings(monkeypatch, llm_provider=name)
    with pytest.raises(MissingAPIKeyError) as info:
        get_provider(name)
    assert PRESETS[name].env_key in str(info.value) and "mock" in str(info.value)
    _settings(monkeypatch, llm_provider=name, llm_model="model-that-does-not-exist",
              **{PRESETS[name].settings_field: "k" * 20})
    with pytest.raises(ValueError, match="Unsupported LLM model"):
        get_provider(name)


def test_configured_preset_builds_openai_compatible_provider(monkeypatch) -> None:
    name = next(iter(PRESETS))
    _settings(monkeypatch, llm_provider=name, **{PRESETS[name].settings_field: "k" * 20})
    provider = get_provider(name)
    assert isinstance(provider, OpenAIProvider) and provider.name == name


def test_mask_key_and_missing_message_never_expose_secret() -> None:
    assert mask_key("") == "(chưa đặt)"
    assert mask_key("ab") == "ab..."
    assert mask_key("sk-verysecretvalue") == "sk-ver..."
    preset = next(iter(PRESETS.values()))
    text = missing_key_message(preset)
    assert preset.key_url in text and preset.env_key in text


def test_factory_pins_one_agent_revision_and_reloads_next_turn(tmp_path, monkeypatch) -> None:
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    monkeypatch.setenv("LAPLACE_AI_CONFIG_DIR", str(tmp_path))
    (tmp_path / "agent.env").write_text(
        "LAPLACE_LLM_PROVIDER=gemini\n"
        "LAPLACE_LLM_MODEL=gemini-2.5-flash\n"
        "LAPLACE_GEMINI_API_KEY=initial-test-key\n"
    )
    base = Settings()
    first = base.for_agent()
    store = SettingsStore.for_agent(tmp_path)
    store.save_llm(
        revision=store.snapshot()["revision"], provider="openai", model="gpt-4o",
        api_key="replacement-test-key", max_completion_tokens=512,
    )
    pinned = get_provider(settings=first)
    assert (pinned.name, pinned.model, pinned._api_key) == (
        "gemini", "gemini-2.5-flash", "initial-test-key",
    )
    assert first.llm_max_completion_tokens == 2048
    current = get_provider()
    assert (current.name, current.model, current._api_key) == (
        "openai", "gpt-4o", "replacement-test-key",
    )
    assert base.for_agent().llm_max_completion_tokens == 512
    store.save_llm(
        revision=store.snapshot()["revision"], provider="mock", model="", api_key="",
    )
    assert isinstance(get_provider(), MockLLM)
    assert base.for_agent().llm_max_completion_tokens == 512


def test_agent_settings_are_opt_in() -> None:
    settings = Settings(_env_file=None, llm_provider="mock", llm_max_completion_tokens=42)
    assert settings.for_agent() is settings
    assert isinstance(get_provider(settings=settings), MockLLM)
