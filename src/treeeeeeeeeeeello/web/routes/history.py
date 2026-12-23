"""Version history: one object's recorded versions, and what changed across the store."""

from __future__ import annotations

import json
from typing import Annotated

from fastapi import FastAPI, HTTPException, Path, Query, Request
from fastapi.responses import HTMLResponse

from ... import history, query
from ..deps import DB, Web, guard

Seq = Annotated[int, Path(ge=0, le=2**62)]


def _number(value: str, what: str) -> int | None:
    """A form field left empty is no filter."""
    if not (value := value.strip().removeprefix("#")):
        return None
    if not (value.isascii() and value.isdigit() and len(value) <= 18):
        raise HTTPException(400, f"{what} is a number, not {value[:40]!r}")
    return int(value)


def register(app: FastAPI, web: Web) -> None:
    web.templates.env.globals.update(
        is_text_change=history.is_text, text_diff=history.text_diff
    )

    @app.get("/changes", response_class=HTMLResponse)
    def changes(
        request: Request,
        ctx: DB,
        kind: str = "",
        board: str = "",
        run: str = "",
        before: str = "",
    ):
        """What syncs and imports recorded lately, by kind, board or run."""
        if kind and kind not in history.KINDS:
            raise HTTPException(400, f"no such kind: {kind[:40]!r}")
        run_id = _number(run, "a sync run")
        page = history.recent(
            ctx.conn, kind or None, board or None, run_id, _number(before, "a version")
        )
        return web.render(
            request,
            "changes.html",
            versions=page["versions"],
            next=page["next"],
            run=guard(lambda: history.run_summary(ctx.conn, run_id))
            if run_id is not None
            else None,
            kinds=history.KINDS,
            boards=query.rows(
                ctx.conn, "SELECT id, name FROM boards ORDER BY name COLLATE NOCASE"
            ),
            filters={"kind": kind, "board": board, "run": run_id},
        )

    @app.get("/history/version/{seq}/raw", response_class=HTMLResponse)
    def version_raw(request: Request, ctx: DB, seq: Seq):
        """The JSON of one version, loaded when it is asked for."""
        raw = guard(lambda: history.raw(ctx.conn, seq))
        text = json.dumps(raw, indent=2, ensure_ascii=False, sort_keys=True)
        return web.render(request, "_history_raw.html", text=text)

    @app.get("/history/{kind}/{object_id:path}", response_class=HTMLResponse)
    def object_history(
        request: Request,
        ctx: DB,
        kind: str,
        object_id: str,
        a: str = "",
        b: str = "",
        before: Annotated[int | None, Query(ge=0, le=2**62)] = None,
    ):
        """Every version of one object, with what changed; compare any two."""
        first, second = _number(a, "a version"), _number(b, "a version")
        page = guard(lambda: history.versions(ctx.conn, kind, object_id, before))
        if first is None:
            first, second = second, None
        compared = (
            guard(lambda: history.compare(ctx.conn, kind, object_id, first, second))
            if first is not None
            else None
        )
        every = history.version_list(ctx.conn, kind, object_id)
        latest = guard(
            lambda: history.versions(ctx.conn, kind, object_id, limit=1)["versions"][0]
        )
        board = query.rows(
            ctx.conn, "SELECT id, name FROM boards WHERE id = ?", (latest["board_id"],)
        )
        return web.render(
            request,
            "history.html",
            kind=kind,
            object_id=object_id,
            latest=latest,
            board=board[0] if board else None,
            versions=page["versions"],
            next=page["next"],
            every=every,
            compared=compared,
        )
