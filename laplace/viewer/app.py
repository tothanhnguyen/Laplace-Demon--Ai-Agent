"""Observation pages, with opt-in dashboard login and local configuration forms."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import RedirectResponse

from laplace.db import bind_engine, get_engine, session_scope
from laplace.viewer import ai, conversations, login, queries
from laplace.viewer.common import build_templates, parse_date

if TYPE_CHECKING:
    from laplace.settings_store import SettingsStore


def create_app(
    database_url: str | None = None, *, enable_settings: bool = False,
    settings_store: SettingsStore | None = None,
) -> FastAPI:
    """Bind the process to ``database_url`` (default: configured) and build the app.

    The viewer never migrates or mutates: ``init_db`` would interrupt reserved LLM
    accounting rows of a bot running on the same file, so only the engine is opened.
    """
    if database_url:
        prefix = "sqlite:///"
        if database_url.startswith(prefix) and not Path(database_url[len(prefix):]).is_file():
            raise FileNotFoundError(f"database file not found: {database_url[len(prefix):]}")
        bind_engine(database_url)
    get_engine()
    app = FastAPI(
        title="Laplace's Demon — quan sát", docs_url=None, redoc_url=None, openapi_url=None
    )
    templates = build_templates()
    templates.env.globals["settings_enabled"] = enable_settings
    ai.register(app, templates)
    from laplace.viewer import personal

    personal.register(app, templates)
    if enable_settings:
        from laplace.settings_store import SettingsStore
        from laplace.viewer.settings_routes import register

        register(app, templates, settings_store if settings_store is not None else SettingsStore())

    @app.get("/")
    def home() -> RedirectResponse:
        return RedirectResponse("/tasks", status_code=307)

    @app.get("/tasks")
    def tasks(
        request: Request, status: str | None = None,
        date_from: str | None = Query(None, alias="from"),
        date_to: str | None = Query(None, alias="to"), page: int = Query(1, ge=1),
    ):
        start, end = parse_date(date_from), parse_date(date_to, end=True)
        with session_scope() as session:
            data = queries.list_tasks(
                session, status=status or None, date_from=start, date_to=end, page=page
            )
        return templates.TemplateResponse(request, "tasks.html", {
            **data, "status": status or "", "date_from": date_from or "", "date_to": date_to or "",
        })

    @app.get("/tasks/{task_id}")
    def task(request: Request, task_id: int):
        with session_scope() as session:
            data = queries.task_detail(session, task_id)
            if data is None:
                raise HTTPException(status_code=404, detail="task not found")
            return templates.TemplateResponse(request, "task_detail.html", data)

    from laplace.viewer.stats_routes import register as register_stats

    conversations.register(app, templates)
    register_stats(app, templates)
    # Register last so even optional routes and middleware sit behind this boundary.
    login.register(app, templates)
    return app
