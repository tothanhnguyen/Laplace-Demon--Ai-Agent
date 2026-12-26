"""Deployment-specific settings (Sprint 8): upload dir and 9Router address overrides."""

import laplace.config
from laplace.config import Settings
from laplace.llm.base import get_provider


def test_router9_base_url_follows_settings(monkeypatch) -> None:
    monkeypatch.setattr(
        laplace.config, "Settings",
        lambda: Settings(_env_file=None, llm_provider="router9", llm_model="cx/gpt-5.6-luna",
                         router9_api_key="k" * 20,
                         router9_base_url="http://host.docker.internal:20128/v1"),
    )
    provider = get_provider("router9")
    assert provider._base_url == "http://host.docker.internal:20128/v1"


def test_upload_dir_default_and_override() -> None:
    assert Settings(_env_file=None).upload_dir == "var/uploads"
    assert Settings(_env_file=None, upload_dir="/data/uploads").upload_dir == "/data/uploads"
