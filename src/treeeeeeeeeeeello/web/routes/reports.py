"""Reports: charts, and the cards behind each number (page and CSV)."""

from __future__ import annotations

import re

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from ... import query, refs
from ... import report as reports
from ..deps import DB, Ctx, Web


def register(app: FastAPI, web: Web) -> None:
    def report_scope(
        ctx: Ctx, workspace: str | None, board: str | None, closed: bool = False
    ) -> reports.Scope:
        try:
            return reports.scope(ctx.conn, workspace or None, board or None, closed)
        except (reports.ReportError, refs.RefError) as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get("/report", response_class=HTMLResponse)
    def report_page(
        request: Request,
        ctx: DB,
        workspace: str | None = None,
        board: str | None = None,
        closed: bool = False,
        grain: str = "month",
    ):
        """The report for everything, one workspace, one board, or closed boards."""
        sc = report_scope(ctx, workspace, board, closed)
        try:
            data = reports.build(ctx.conn, sc, grain)
        except reports.ReportError as exc:
            raise HTTPException(400, str(exc)) from exc
        return web.render(
            request,
            "report.html",
            r=data,
            sc=sc,
            grain=grain,
            workspaces=reports.workspaces(ctx.conn),
            boards=query.boards(ctx.conn),
            stale_buckets=reports.STALE_BUCKETS,
        )

    def report_cards_for(ctx: Ctx, sc: reports.Scope, metric: str) -> list[dict]:
        try:
            return reports.cards(ctx.conn, sc.board_ids, metric)
        except reports.ReportError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/report/cards", response_class=HTMLResponse)
    def report_cards(
        request: Request,
        ctx: DB,
        metric: str,
        workspace: str | None = None,
        board: str | None = None,
        closed: bool = False,
    ):
        """The cards behind one number of the report."""
        sc = report_scope(ctx, workspace, board, closed)
        cards = report_cards_for(ctx, sc, metric)
        list_name = None
        if metric.startswith("list:"):
            row = ctx.conn.execute(
                "SELECT name FROM lists WHERE id = ?", (metric[5:],)
            ).fetchone()
            list_name = row[0] if row else None
        return web.render(
            request,
            "report_cards.html",
            cards=cards,
            metric=metric,
            sc=sc,
            list_name=list_name,
            title=reports.describe(metric),
        )

    @app.get("/report/cards.csv")
    def report_cards_csv(
        ctx: DB,
        request: Request,
        metric: str,
        workspace: str | None = None,
        board: str | None = None,
        closed: bool = False,
    ):
        """The same cards as CSV."""
        import csv
        import io

        sc = report_scope(ctx, workspace, board, closed)
        out = io.StringIO()
        columns = (
            "ref",
            "name",
            "board",
            "list",
            "created_at",
            "date_last_activity",
            "due",
            "due_complete",
            "open_items",
            "closed",
            "local_modified",
        )
        writer = csv.writer(out)
        writer.writerow([*columns, "link"])
        base = str(request.base_url).rstrip("/")
        for c in report_cards_for(ctx, sc, metric):
            writer.writerow(
                [*(c[k] for k in columns), f"{base}/b/{c['board_id']}#card={c['id']}"]
            )
        name = re.sub(r"[^\w.-]+", "_", f"{sc.label} {metric}").strip("_")[:80]
        return Response(
            out.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{name}.csv"'},
        )
