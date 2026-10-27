"""python -m laplace.viewer: argument parsing hands off to the loopback server."""

from laplace.viewer import __main__ as viewer_main


def test_viewer_main_parses_port_and_db(monkeypatch, capsys) -> None:
    captured = {}
    monkeypatch.setattr(viewer_main, "serve", lambda **kw: captured.update(kw))
    viewer_main.main(["--port", "9100", "--db", "sqlite:///x.db"])
    assert captured == {"port": 9100, "database_url": "sqlite:///x.db", "host": "127.0.0.1"}
    assert "127.0.0.1:9100" in capsys.readouterr().out
