"""Retrieval evaluation (pooled, blind judging)."""

from __future__ import annotations

import json
import time
from typing import Annotated

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from ...plugins import evaluation
from ..deps import DB, Web, guard


def register(app: FastAPI, web: Web) -> None:
    @app.get("/eval", response_class=HTMLResponse)
    def eval_home(request: Request, ctx: DB):
        run = evaluation.latest_run(ctx.conn)
        return web.render(
            request,
            "eval.html",
            run=run,
            queries=evaluation.queries(ctx.conn),
            progress=evaluation.progress(ctx.conn, run["id"]) if run else {},
            next_todo=evaluation.next_to_judge(ctx.conn, run["id"]) if run else None,
            metrics=evaluation.metrics(ctx.conn, run["id"]) if run else [],
            coverage=json.loads(run["coverage"] or "{}") if run else {},
            strategies=evaluation.DEFAULT_TEMPLATES,
        )

    @app.post("/eval/run", response_class=HTMLResponse)
    def eval_start(request: Request):
        """A new eval run as a background job; the page reloads when it finishes."""
        profiles = web.all_profiles()
        templates = list(evaluation.DEFAULT_TEMPLATES)
        job = web.jobs.submit(
            "eval",
            f"eval|{time.time()}",
            f"eval run: {len(profiles)} models × {', '.join(templates)} + BM25",
            lambda jc: {
                "run_id": evaluation.run(
                    jc.conn, profiles, templates, progress=jc.progress
                )
            },
            {"templates": templates, "profiles": [p.name for p in profiles]},
        )
        return web.render(
            request,
            "_job_poll.html",
            job=job.view(),
            ahead=web.jobs.ahead_of(job),
            reload=True,
        )

    @app.get("/eval/{query_id}", response_class=HTMLResponse)
    def eval_query(request: Request, ctx: DB, query_id: int):
        run = evaluation.latest_run(ctx.conn)
        q = next((q for q in evaluation.queries(ctx.conn) if q["id"] == query_id), None)
        if run is None or q is None:
            raise HTTPException(404, "no eval run or unknown query")
        return web.render(
            request,
            "eval_query.html",
            run=run,
            q=q,
            pool=evaluation.pool(ctx.conn, run["id"], query_id),
            strategies=json.loads(run["strategies"]),
            queries=evaluation.queries(ctx.conn),
            next_todo=evaluation.next_to_judge(ctx.conn, run["id"], after=query_id),
        )

    @app.post("/eval/{query_id}/judge", response_class=HTMLResponse)
    def eval_judge(
        request: Request,
        ctx: DB,
        query_id: int,
        card_id: Annotated[str, Form()],
        grade: Annotated[int, Form()],
    ):
        guard(lambda: evaluation.judge(ctx.conn, query_id, card_id, grade))
        return web.render(
            request, "_eval_grade.html", query_id=query_id, card_id=card_id, grade=grade
        )

    @app.post("/eval/queries", response_class=HTMLResponse)
    def eval_add_query(ctx: DB, text: Annotated[str, Form()]):
        if text.strip():
            evaluation.add_query(ctx.conn, text)
        return Response(status_code=204, headers={"HX-Refresh": "true"})
