"""Routes for /stats and /evals pages plus their CSV exports."""

from __future__ import annotations

import json
import re
import secrets
from contextlib import contextmanager

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse, Response
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from laplace.accounts import configured
from laplace.db import session_scope
from laplace.evals import benchmark, dashboard, models
from laplace.viewer import evals_view, queries, stats
from laplace.viewer.common import parse_date
from laplace.viewer.settings_routes import _form


def _csv_response(body: str, filename: str) -> PlainTextResponse:
    filename = re.sub(r"[^A-Za-z0-9._-]", "_", filename)
    return PlainTextResponse(
        body, media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@contextmanager
def _run_session(run_id: str):
    if not configured():
        with session_scope() as session:
            yield session, {}
        return
    directory = dashboard.completed(run_id)
    if not directory:
        raise HTTPException(404, "run not found")
    # This read-only connection must not rebind the viewer's live engine.
    url = (directory / "laplace.db").resolve().as_uri()
    engine = create_engine(f"sqlite:///{url}?mode=ro&uri=true")
    try:
        with Session(engine, info={"isolated_evaluation": True}) as session:
            metadata = json.loads((directory / "summary.json").read_text(encoding="utf-8"))
            yield session, {
                key: dashboard.describe(value) for key, value in metadata["descriptions"].items()
            }
    finally:
        engine.dispose()


def _detail(run_id: str) -> dict:
    with _run_session(run_id) as (session, descriptions):
        data = evals_view.run_detail(session, run_id)
        if data is None:
            raise HTTPException(404, "run not found")
        session.expunge_all()
        if configured():
            data["run"].model = models.display_name(data["run"].model)
        return dict(data, isolated=configured(), descriptions=descriptions)


def register(app: FastAPI, templates) -> None:
    @app.get("/stats")
    def stats_page(
        request: Request, date_from: str | None = Query(None, alias="from"),
        date_to: str | None = Query(None, alias="to"),
    ):
        start, end = parse_date(date_from), parse_date(date_to, end=True)
        with session_scope() as session:
            data = stats.task_stats(session, date_from=start, date_to=end)
        return templates.TemplateResponse(request, "stats.html", {
            **data, "date_from": date_from or "", "date_to": date_to or "",
        })

    @app.get("/stats.csv")
    def stats_csv(
        date_from: str | None = Query(None, alias="from"),
        date_to: str | None = Query(None, alias="to"),
    ):
        start, end = parse_date(date_from), parse_date(date_to, end=True)
        with session_scope() as session:
            data = stats.task_stats(session, date_from=start, date_to=end)
        return _csv_response(stats.stats_csv(data["by_day"]), "stats.csv")

    @app.get("/evals")
    def evals_page(request: Request, notice: str = "", discover: bool = False):
        if not configured():
            with session_scope() as session:
                runs = evals_view.list_runs(session)
                return templates.TemplateResponse(request, "evals.html", {"runs": runs})
        progress = dashboard.status()
        runs, comparison = dashboard.history()
        for row in [progress, *runs, *comparison]:
            row["model"] = models.display_name(row["model"])
        choices = models.choices(discover=discover) if progress["state"] != "running" else {}
        return templates.TemplateResponse(request, "evals.html", {
            "interactive": True, "progress": progress, "runs": runs, "comparison": comparison,
            "count": dashboard.suite_info()[0], "choices": choices,
            "benchmark_count": dashboard.benchmark_count(), "benchmark_repeats": benchmark.REPEATS,
            "more_models": not discover and any(k.startswith("chatgpt:") for k in choices),
            "notice": {
                "busy": "Một lượt đang chạy. Vui lòng đợi kết quả.",
                "model": "Mô hình không khả dụng. Kiểm tra kết nối AI.",
                "confirm": "Hãy xác nhận chi phí trước khi chạy mô hình thật.",
            }.get(notice),
        })

    if configured():
        @app.post("/evals/start")
        async def start(request: Request):
            if not request.state.account.admin:
                raise HTTPException(403)
            try:
                fields = await _form(request, {"csrf_token", "model"},
                                     optional=frozenset({"confirm", "mode"}))
            except ValueError:
                raise HTTPException(400) from None
            if not secrets.compare_digest(fields["csrf_token"].encode(),
                                          request.state.logout_csrf.encode()):
                raise HTTPException(403)
            model = fields["model"]
            mode = fields.get("mode", "standard")
            if mode not in ("standard", "tokens"):
                raise HTTPException(400)
            if model != "mock":
                if fields.get("confirm") != "yes":
                    return RedirectResponse("/evals?notice=confirm", 303)
                available = await run_in_threadpool(models.choices)
                if model.startswith("chatgpt:") and model not in available:
                    available = await run_in_threadpool(models.choices, discover=True)
                if model not in available:
                    return RedirectResponse("/evals?notice=model", 303)
            started = await run_in_threadpool(dashboard.start, model, mode)
            return RedirectResponse("/evals" if started else "/evals?notice=busy", 303)

        @app.get("/evals/status")
        def progress():
            return dashboard.status()

        @app.get("/evals/{run_id}/tasks/{task_id}")
        def eval_task(request: Request, run_id: str, task_id: int):
            with _run_session(run_id) as (session, _):
                data = queries.task_detail(session, task_id)
                if not data:
                    raise HTTPException(404, "task not found")
                return templates.TemplateResponse(
                    request, "task_detail.html", dict(data, eval_id=run_id),
                )

    @app.get("/evals/{run_id}.csv")
    def eval_run_csv(run_id: str):
        if configured() and (result := dashboard.token_result(run_id)):
            return FileResponse(result["csv_path"], media_type="text/csv", filename=f"{run_id}.csv")
        data = _detail(run_id)
        return _csv_response(evals_view.run_csv(data["results"]), f"{run_id}.csv")

    @app.get("/evals/{run_id}.pdf")
    def eval_pdf(run_id: str):
        from laplace.viewer.eval_pdf import render, render_benchmark

        filename = re.sub(r"[^A-Za-z0-9._-]", "_", run_id)
        if configured() and (result := dashboard.token_result(run_id)):
            content = render_benchmark(result)
        else:
            content = render(_detail(run_id))
        return Response(content, media_type="application/pdf", headers={
            "Content-Disposition": f'attachment; filename="{filename}.pdf"',
        })

    @app.get("/evals/{run_id}")
    def eval_run_page(request: Request, run_id: str):
        if configured() and (result := dashboard.token_result(run_id)):
            return templates.TemplateResponse(request, "token_benchmark.html", {
                "benchmark": result,
            })
        return templates.TemplateResponse(request, "eval_run.html", _detail(run_id))
