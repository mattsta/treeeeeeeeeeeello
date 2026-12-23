"""The start page and real boards."""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse

from ...plugins import synthetic as plugin_synthetic
from .. import views
from ..deps import DB, Web, guard


def register(app: FastAPI, web: Web) -> None:
    @app.get("/", response_class=HTMLResponse)
    def index(request: Request, ctx: DB):
        """The home page: synthetic boards, then every open board by workspace."""
        return web.render(
            request,
            "index.html",
            workspaces=views.workspaces_with_boards(ctx.conn),
            closed_boards=ctx.conn.execute(
                "SELECT count(*) FROM boards WHERE closed = 1 AND deleted = 0"
            ).fetchone()[0],
            synthetic=plugin_synthetic.definitions(ctx.conn),
            sync=web.syncer.status,
        )

    @app.get("/b/{board_id}", response_class=HTMLResponse)
    def board(
        request: Request,
        ctx: DB,
        board_id: str,
        q: str = "",
        label: str = "",
        member: str = "",
        status: str = "open",
    ):
        """One board as columns of cards."""
        filters = views.BoardFilters(q, label, member, status)
        header = guard(lambda: views.board_header(ctx.conn, board_id))
        return web.render(
            request,
            "board.html",
            board=header,
            filters=filters,
            columns=views.board_columns(ctx.conn, board_id, filters),
            all_lists=views.board_lists(ctx.conn, board_id),
        )

    @app.get("/b/{board_id}/columns", response_class=HTMLResponse)
    def board_columns(
        request: Request,
        ctx: DB,
        board_id: str,
        q: str = "",
        label: str = "",
        member: str = "",
        status: str = "open",
    ):
        """The columns alone, filtered by text, label, member and status."""
        filters = views.BoardFilters(q, label, member, status)
        url = f"/b/{board_id}" + (f"?{filters.as_query()}" if filters.active else "")
        return web.render(
            request,
            "_columns.html",
            board={"id": board_id},
            filters=filters,
            columns=views.board_columns(ctx.conn, board_id, filters),
            headers={"HX-Replace-Url": url},
        )
