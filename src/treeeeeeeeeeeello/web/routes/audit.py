"""Audit of local edits: the page, reverting one op, the pending-changes badge."""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse

from .. import views
from ..deps import DB, Web, guard


def register(app: FastAPI, web: Web) -> None:
    @app.get("/audit", response_class=HTMLResponse)
    def audit(request: Request, ctx: DB):
        return web.render(request, "audit.html", **views.audit(ctx.conn, ctx.layer))

    @app.post("/ops/{op_id}/revert", response_class=HTMLResponse)
    def revert_op(request: Request, ctx: DB, op_id: int):
        guard(lambda: ctx.layer.revert(op_id))
        return web.render(
            request,
            "_audit_local.html",
            **views.audit(ctx.conn, ctx.layer),
            headers={"HX-Trigger": "localChanged"},
        )

    @app.get("/local/badge", response_class=HTMLResponse)
    def local_badge(request: Request, ctx: DB):
        count = ctx.conn.execute("SELECT count(*) FROM local_changes").fetchone()[0]
        return web.render(request, "_local_badge.html", count=count)
