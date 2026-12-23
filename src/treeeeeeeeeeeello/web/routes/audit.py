"""Audit of local edits and syncs: the page, reverting one op, checking and repairing
the local patches, the pending-changes badge."""

from __future__ import annotations

from typing import Annotated

from fastapi import FastAPI, Query, Request
from fastapi.responses import HTMLResponse

from ... import query
from .. import views
from ..deps import DB, Ctx, Web, guard

CALLS = 100  # API calls shown before "show all"


def register(app: FastAPI, web: Web) -> None:
    @app.get("/audit", response_class=HTMLResponse)
    def audit(
        request: Request,
        ctx: DB,
        run: Annotated[int | None, Query(ge=0, le=2**62)] = None,
        calls: Annotated[int, Query(ge=1, le=100_000)] = CALLS,
    ):
        """`run` chooses whose API calls to list (default: the latest run's)."""
        page = views.audit(ctx.conn, ctx.layer)
        page["calls"] = query.api_calls(ctx.conn, run, calls + 1)
        return web.render(
            request,
            "audit.html",
            **page,
            calls_run=run,
            calls_limit=calls,
        )

    @app.post("/ops/{op_id}/revert", response_class=HTMLResponse)
    def revert_op(request: Request, ctx: DB, op_id: int):
        """Undo one local edit, by adding a revert to the op log."""
        guard(lambda: ctx.layer.revert(op_id))
        return web.render(
            request,
            "_audit_local.html",
            **views.audit(ctx.conn, ctx.layer),
            headers={"HX-Trigger": "localChanged"},
        )

    def differences(ctx: Ctx) -> list[str]:
        """LocalLayer.verify over one snapshot: an edit saved between its two reads
        would otherwise look like a disagreement."""
        ctx.conn.execute("BEGIN")
        try:
            return ctx.layer.verify()
        finally:
            ctx.conn.rollback()

    @app.get("/audit/patches", response_class=HTMLResponse)
    def patches(request: Request, ctx: DB):
        """Whether the local patches agree with the op log."""
        return web.render(
            request,
            "_audit_patches.html",
            differences=differences(ctx),
            repaired=None,
        )

    @app.post("/audit/repair", response_class=HTMLResponse)
    def repair(request: Request, ctx: DB):
        """What `local repair` does."""
        repaired = ctx.layer.repair()
        web.hub.notify_all({"type": "resync", "why": "local edits were repaired"})
        return web.render(
            request,
            "_audit_patches.html",
            differences=differences(ctx),
            repaired=repaired,
            headers={"HX-Trigger": "localChanged"},
        )

    @app.get("/local/badge", response_class=HTMLResponse)
    def local_badge(request: Request, ctx: DB):
        """The number of pending local changes, for the top bar."""
        count = ctx.conn.execute("SELECT count(*) FROM local_changes").fetchone()[0]
        return web.render(request, "_local_badge.html", count=count)
