"""Observability: model calls, plugin runs, embedding profiles."""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse

from ... import refs
from ...models import calls as model_calls
from .. import views
from ..deps import DB, Web, guard


def register(app: FastAPI, web: Web) -> None:
    @app.get("/models", response_class=HTMLResponse)
    def model_calls_page(
        request: Request,
        ctx: DB,
        run: int | None = None,
        card: str | None = None,
        limit: int = 200,
    ):
        card_id = (
            guard(lambda: refs.resolve_one(ctx.conn, "card", card)) if card else None
        )
        return web.render(
            request,
            "model_calls.html",
            calls=model_calls(ctx.conn, run, card_id, limit),
            run=run,
            card=card,
            profiles=views.embedding_profiles_view(web.config),
        )

    @app.get("/models/{call_id}", response_class=HTMLResponse)
    def model_call_page(request: Request, ctx: DB, call_id: int):
        return web.render(
            request,
            "model_call.html",
            c=guard(lambda: views.model_call_view(ctx.conn, call_id)),
        )

    @app.get("/c/{card_id}/models", response_class=HTMLResponse)
    def card_models(request: Request, ctx: DB, card_id: str):
        return web.render(
            request, "_card_models.html", m=views.card_models_view(ctx.conn, card_id)
        )

    @app.get("/runs", response_class=HTMLResponse)
    def plugin_runs_page(request: Request, ctx: DB, build: int | None = None):
        return web.render(
            request,
            "plugin_runs.html",
            runs=views.plugin_runs_view(ctx.conn, build),
            build=build,
        )

    @app.get("/runs/{run_id}", response_class=HTMLResponse)
    def plugin_run_page(request: Request, ctx: DB, run_id: int):
        return web.render(
            request,
            "plugin_run.html",
            r=guard(lambda: views.plugin_run_view(ctx.conn, run_id)),
        )
