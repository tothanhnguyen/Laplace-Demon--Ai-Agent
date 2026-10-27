"""python -m laplace: every top-level mode dispatches without network."""

import pytest

from laplace import __main__ as cli
from laplace.db import reset_engine_for_tests


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("LAPLACE_LLM_PROVIDER", "mock")
    monkeypatch.setenv("LAPLACE_DATABASE_URL", f"sqlite:///{tmp_path / 'cli.db'}")
    monkeypatch.setenv("LAPLACE_LOG_LEVEL", "WARNING")
    yield
    reset_engine_for_tests(None)


def _run(monkeypatch, capsys, *argv) -> str:
    monkeypatch.setattr("sys.argv", ["laplace", *argv])
    cli.main()
    return capsys.readouterr().out


def test_default_prints_ready_banner(monkeypatch, capsys) -> None:
    out = _run(monkeypatch, capsys)
    assert "is ready" in out and "log_level=WARNING" in out


def test_sample_agent_runs_offline(monkeypatch, capsys) -> None:
    out = _run(monkeypatch, capsys, "--sample-agent")
    assert "status=" in out and "completion_reason=" in out


def test_chat_turn_uses_mock_provider_and_prints_usage(monkeypatch, capsys) -> None:
    out = _run(monkeypatch, capsys, "--chat", "xin chào")
    assert "[mock]" in out and "usage: logical_calls=" in out


def test_bot_and_viewer_flags_dispatch(monkeypatch, capsys) -> None:
    calls = []
    monkeypatch.setattr("laplace.bot.runner.main", lambda: calls.append("bot"))
    monkeypatch.setattr(
        "laplace.viewer.__main__.serve",
        lambda *, port, database_url, host: calls.append(("viewer", port, database_url, host)),
    )
    _run(monkeypatch, capsys, "--bot")
    _run(monkeypatch, capsys, "--viewer", "--port", "9001", "--db", "sqlite:///x.db")
    assert calls == ["bot", ("viewer", 9001, "sqlite:///x.db", "127.0.0.1")]
