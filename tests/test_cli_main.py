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


def test_sample_agent_runs_offline(monkeypatch, capsys) -> None:
    out = _run(monkeypatch, capsys, "--sample-agent")
    assert "status=" in out and "completion_reason=" in out


def test_chat_turn_uses_mock_provider_and_prints_usage(monkeypatch, capsys) -> None:
    out = _run(monkeypatch, capsys, "--chat", "xin chào")
    assert "[mock]" in out and "usage: logical_calls=" in out


@pytest.mark.parametrize("args", [
    ("--settings",),
    ("--settings", "--bot"),
    ("--viewer", "--settings", "--chat", "hello"),
    ("--viewer", "--settings", "--host", "0.0.0.0"),
])
def test_settings_requires_exclusive_local_viewer_mode(monkeypatch, capsys, args) -> None:
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, capsys, *args)
    assert exc.value.code == 2
