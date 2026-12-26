"""``python -m laplace.viewer``: serve the observation pages on 127.0.0.1 only."""

from __future__ import annotations

import argparse

import uvicorn

from laplace.viewer.app import create_app

LOCALHOST = "127.0.0.1"
DEFAULT_PORT = 8787


def serve(
    *, port: int = DEFAULT_PORT, database_url: str | None = None, host: str = LOCALHOST,
    enable_settings: bool = False,
) -> None:
    """Loopback by default: the pages expose task content and have no authentication.

    ``host`` exists only for containers, where the port is published to the
    host's 127.0.0.1 by compose; never pass 0.0.0.0 on a bare machine.
    """
    if enable_settings and host not in {LOCALHOST, "::1"}:
        raise ValueError("Settings chỉ được mở trên 127.0.0.1 hoặc ::1.")
    app = create_app(database_url, enable_settings=enable_settings)
    options = {"proxy_headers": False} if enable_settings else {}
    uvicorn.run(app, host=host, port=port, log_level="warning", **options)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Laplace's Demon observation viewer")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--host", default=LOCALHOST, help="bind address; 0.0.0.0 only in Docker")
    parser.add_argument("--db", default=None, help="SQLAlchemy URL, e.g. sqlite:///var/evals/x/laplace.db")
    parser.add_argument("--settings", action="store_true", help="enable local configuration forms")
    args = parser.parse_args(argv)
    if args.settings and args.host not in {LOCALHOST, "::1"}:
        parser.error("Settings chỉ được mở trên 127.0.0.1 hoặc ::1.")
    url_host = f"[{args.host}]" if ":" in args.host else args.host
    print(f"Viewer: http://{url_host}:{args.port}/tasks (không xác thực, chỉ dùng cục bộ)")
    serve(port=args.port, database_url=args.db, host=args.host, enable_settings=args.settings)


if __name__ == "__main__":
    main()
