"""Settings must never be exposed through a non-loopback listener."""

import pytest

from laplace.viewer import __main__ as viewer_main


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.2", "localhost"])
def test_settings_server_rejects_nonliteral_loopback_before_opening_database(host) -> None:
    with pytest.raises(ValueError):
        viewer_main.serve(
            host=host, enable_settings=True, database_url="sqlite:////missing/settings.db",
        )


@pytest.mark.parametrize("host", ["0.0.0.0", "::"])
def test_viewer_cli_rejects_public_settings_listener(host) -> None:
    with pytest.raises(SystemExit) as exc:
        viewer_main.main(["--settings", "--host", host, "--db", "sqlite:////missing/x.db"])
    assert exc.value.code == 2
