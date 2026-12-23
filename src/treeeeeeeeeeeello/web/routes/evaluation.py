"""Retrieval evaluation (pooled, blind judging)."""

from __future__ import annotations

import json
import time
from typing import Annotated, Any

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from ...plugins import evaluation
from ..deps import DB, Ctx, Web, guard

RELOAD = {"HX-Refresh": "true"}


def register(app: FastAPI, web: Web) -> None:
    @app.get("/eval", response_class=HTMLResponse)
    def eval_home(request: Request, ctx: DB):
        """Retrieval evaluation: queries, grading progress, and metrics per strategy."""
        run = evaluation.latest_run(ctx.conn)
        return web.render(
            request,
            "eval.html",
            run=run,
            overview=evaluation.overview(ctx.conn),
            retired=evaluation.queries(ctx.conn, retired=True),
            metrics=evaluation.metrics(ctx.conn, run["id"]) if run else [],
            basis=evaluation.basis(ctx.conn, run["id"]) if run else None,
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

    def ranked_query(ctx: Ctx, query_id: int) -> tuple[dict[str, Any], dict[str, Any]]:
        """(latest run, query), for pages that need both."""
        run = evaluation.latest_run(ctx.conn)
        q = next((q for q in evaluation.queries(ctx.conn) if q["id"] == query_id), None)
        if run is None or q is None:
            raise HTTPException(404, "no eval run, or an unknown or retired query")
        return run, q

    @app.get("/eval/{query_id}", response_class=HTMLResponse)
    def eval_query(request: Request, ctx: DB, query_id: int):
        """Grade one query's pooled results, blind."""
        run, q = ranked_query(ctx, query_id)
        return web.render(
            request,
            "eval_query.html",
            run=run,
            q=q,
            pool=evaluation.pool(ctx.conn, run["id"], query_id),
            strategies=json.loads(run["strategies"]),
            next_todo=evaluation.next_to_judge(ctx.conn, run["id"], after=query_id),
        )

    @app.get("/eval/{query_id}/metrics", response_class=HTMLResponse)
    def eval_query_metrics(request: Request, ctx: DB, query_id: int):
        """How every strategy did on one query. Names strategies, so it is a page of
        its own and never part of grading."""
        run, q = ranked_query(ctx, query_id)
        rows = evaluation.query_metrics(ctx.conn, run["id"], query_id=query_id)
        return web.render(
            request,
            "eval_query_metrics.html",
            run=run,
            q=q,
            progress=evaluation.progress(ctx.conn, run["id"]).get(query_id),
            rows=sorted(rows, key=lambda r: -r["ndcg@10"]),
        )

    @app.post("/eval/{query_id}/judge", response_class=HTMLResponse)
    def eval_judge(
        request: Request,
        ctx: DB,
        query_id: int,
        card_id: Annotated[str, Form()],
        grade: Annotated[int, Form()],
    ):
        """Record a grade (0, 1 or 2) for one card."""
        try:
            guard(lambda: evaluation.judge(ctx.conn, query_id, card_id, grade))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return web.render(
            request, "_eval_grade.html", query_id=query_id, card_id=card_id, grade=grade
        )

    @app.post("/eval/seed")
    def eval_seed(ctx: DB):
        """Add the starter queries to a store that has none."""
        evaluation.seed_queries(ctx.conn)
        return Response(status_code=204, headers=RELOAD)

    @app.post("/eval/queries")
    def eval_add_query(ctx: DB, text: Annotated[str, Form()]):
        """Add a query."""
        try:
            evaluation.add_query(ctx.conn, text)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return Response(status_code=204, headers=RELOAD)

    @app.post("/eval/{query_id}/retire")
    def eval_retire_query(
        ctx: DB, query_id: int, retired: Annotated[bool, Form()] = True
    ):
        """Leave a query out of new runs, grading and metrics, or use it again."""
        guard(lambda: evaluation.retire_query(ctx.conn, query_id, retired))
        return Response(status_code=204, headers=RELOAD)
