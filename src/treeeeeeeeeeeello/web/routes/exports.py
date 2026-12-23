"""Exports: build the whole store as JSON, or a board or workspace as TIX, and download it."""

from __future__ import annotations

import time
from typing import Annotated

from fastapi import FastAPI, Form, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse

from ... import query
from ...interchange import exports
from ..deps import DB, Web, guard


def register(app: FastAPI, web: Web) -> None:
    @app.get("/exports", response_class=HTMLResponse)
    def exports_page(request: Request, ctx: DB, what: str = "store"):
        """Kept exports, and what can be exported."""
        return web.render(
            request,
            "exports.html",
            what=what,
            kept=exports.kept(web.config.data_dir),
            workspaces=query.rows(
                ctx.conn,
                "SELECT w.id, COALESCE(w.display_name, w.name, w.id) AS name FROM workspaces w"
                " WHERE EXISTS (SELECT 1 FROM boards b WHERE b.workspace_id = w.id"
                " AND b.closed = 0 AND b.deleted = 0) ORDER BY name COLLATE NOCASE",
            ),
            boards=query.rows(
                ctx.conn,
                "SELECT id, name, closed FROM boards WHERE deleted = 0"
                " ORDER BY closed, name COLLATE NOCASE",
            ),
        )

    @app.post("/exports", response_class=HTMLResponse)
    def export_start(
        request: Request,
        ctx: DB,
        what: Annotated[str, Form()] = "store",
        key: Annotated[str, Form()] = "export",
        local_edits: Annotated[bool, Form()] = False,
        files: Annotated[bool, Form()] = False,
    ):
        """`what` is "store", "board:<id>" or "workspace:<id>"."""
        if not exports.KEY.fullmatch(key):
            raise HTTPException(
                400, "a source key is lowercase letters, digits and dashes (at most 32)"
            )
        scope, _, object_id = what.partition(":")
        if scope == "store":
            board_ids, name = None, "whole store"
        elif scope in ("board", "workspace"):
            column = "name" if scope == "board" else "COALESCE(display_name, name, id)"
            row = ctx.conn.execute(
                f"SELECT {column} FROM {scope}s WHERE id = ?", (object_id,)
            ).fetchone()
            board_ids = (
                [object_id]
                if scope == "board"
                else exports.choose_boards(ctx.conn, None, object_id)
            )
            if row is None or not board_ids:
                raise HTTPException(404, f"nothing to export: no {scope} {object_id!r}")
            name = row[0]
        else:
            raise HTTPException(400, "choose the whole store, a board or a workspace")

        job = web.jobs.submit(
            "export",
            f"export|{what}|{time.time()}",
            f"export {name}",
            lambda jc: {
                "export": exports.build(
                    jc.conn,
                    web.config.data_dir,
                    board_ids,
                    name,
                    key,
                    local_edits,
                    files,
                    jc.progress,
                )
            },
            {"what": what, "key": key, "local_edits": local_edits, "files": files},
        )
        return web.render(
            request,
            "_job_steps.html",
            job=job.view(steps=True),
            ahead=web.jobs.ahead_of(job),
            url=f"/exports/jobs/{job.id}",
        )

    @app.get("/exports/jobs/{job_id}", response_class=HTMLResponse)
    def export_job(request: Request, job_id: int):
        """Progress of an export being built."""
        job = web.jobs.get(job_id)
        if job is None or job.kind != "export":
            raise HTTPException(404, "that export job is no longer in memory; reload")
        if job.status == "done" and job.result:
            return web.render(request, "_export_done.html", **job.result)
        return web.render(
            request,
            "_job_steps.html",
            job=job.view(steps=True),
            ahead=web.jobs.ahead_of(job),
            url=request.url.path,
        )

    @app.get("/exports/{export_id}/file")
    def export_file(export_id: str):
        """Download a finished export."""
        meta, path = guard(lambda: exports.get(web.config.data_dir, export_id))
        return FileResponse(
            path,
            filename=meta["filename"],
            media_type="application/zip"
            if path.suffix == ".zip"
            else "application/json",
            headers={"X-Content-Type-Options": "nosniff"},
        )

    @app.post("/exports/{export_id}/delete")
    def export_delete(export_id: str):
        """Delete a kept export."""
        guard(lambda: exports.delete(web.config.data_dir, export_id))
        return Response(status_code=204, headers={"HX-Refresh": "true"})
