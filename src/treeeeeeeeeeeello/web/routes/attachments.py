"""Attachments (local files only): what is stored, viewer, raw file, sandboxed TSX/JSX runner."""

from __future__ import annotations

from collections import Counter
from typing import Annotated
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, Response

from ... import attachments, highlight
from .. import runner, views
from ..deps import DB, Web, guard, is_htmx


FILES_PER_PAGE = 200


def register(app: FastAPI, web: Web) -> None:
    @app.get("/attachments", response_class=HTMLResponse)
    def attachment_files(
        request: Request,
        ctx: DB,
        missing: bool = False,
        page: Annotated[int, Query(ge=1, le=10**9)] = 1,
    ):
        """Every uploaded attachment and whether its file is stored here."""
        files = attachments.inventory(ctx.conn, missing_only=missing)
        start = (page - 1) * FILES_PER_PAGE
        return web.render(
            request,
            "attachments.html",
            files=files[start : start + FILES_PER_PAGE],
            total=len(files),
            states=Counter(f["state"] for f in files),
            missing=missing,
            page=page,
            more=len(files) > start + FILES_PER_PAGE,
        )

    @app.get("/a/{attachment_id}", response_class=HTMLResponse)
    def attachment_viewer(request: Request, ctx: DB, attachment_id: str):
        """The attachment viewer: a dialog over the board, or a full page."""
        view = guard(
            lambda: views.attachment_view(ctx.conn, web.config.data_dir, attachment_id)
        )
        return web.render(
            request, "_viewer.html" if is_htmx(request) else "viewer.html", v=view
        )

    @app.get("/a/{attachment_id}/raw")
    def attachment_raw(ctx: DB, attachment_id: str):
        """The stored file itself; types that could run script are served as plain text."""
        att = guard(lambda: attachments.get(ctx.conn, attachment_id))
        try:
            path = attachments.local_file(web.config.data_dir, att)
        except (FileNotFoundError, PermissionError) as exc:
            raise HTTPException(404, str(exc)) from exc
        media_type, sandboxed = attachments.serve_type(att)
        headers = {
            "Content-Disposition": f"inline; filename*=UTF-8''{quote(att.name)}",
            "X-Content-Type-Options": "nosniff",
        }
        if sandboxed:
            headers["Content-Security-Policy"] = "sandbox"
        return FileResponse(path, media_type=media_type, headers=headers)

    @app.get("/a/{attachment_id}/run", response_class=HTMLResponse)
    def attachment_run(request: Request, ctx: DB, attachment_id: str):
        """Sandboxed live preview of a .tsx/.jsx attachment (see web/runner.py)."""
        att = guard(lambda: attachments.get(ctx.conn, attachment_id))
        if att.ext not in runner.RUNNABLE_EXTS:
            raise HTTPException(400, f"{att.name} is not a runnable .tsx/.jsx file")
        try:
            source = attachments.read_text(
                attachments.local_file(web.config.data_dir, att)
            )
        except (FileNotFoundError, PermissionError, ValueError) as exc:
            raise HTTPException(404, str(exc)) from exc
        return web.render(
            request,
            "runner.html",
            file_name=att.name,
            source=source,
            import_map=runner.import_map(),
            cdn=runner.module_cdn_prefix(),
            external=runner.external_query(),
            sucrase_url=runner.sucrase_url(),
            tailwind_url=runner.tailwind_url(),
            headers={
                "Content-Security-Policy": runner.content_security_policy(),
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
            },
        )

    @app.get("/assets/highlight.css")
    def highlight_css():
        """Colours for highlighted code, light and dark."""
        return Response(
            highlight.stylesheet(),
            media_type="text/css",
            headers={"Cache-Control": "public, max-age=3600"},
        )
