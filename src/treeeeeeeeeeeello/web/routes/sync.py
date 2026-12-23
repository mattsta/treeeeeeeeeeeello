"""Syncing the Trello mirror (read-only towards Trello) and its progress."""

from __future__ import annotations

from typing import Annotated

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse

from ..deps import Web


def register(app: FastAPI, web: Web) -> None:
    @app.post("/sync", response_class=HTMLResponse)
    def start_sync(request: Request, full: Annotated[bool, Form()] = False):
        web.syncer.start(full=full)
        return web.render(request, "_sync_status.html", sync=web.syncer.status)

    @app.get("/sync/status", response_class=HTMLResponse)
    def sync_status(request: Request):
        # 286 tells htmx to stop polling once the sync has finished.
        code = 200 if web.syncer.status.running else 286
        return web.render(
            request,
            "_sync_status.html",
            sync=web.syncer.status,
            status_code=code,
            headers=None
            if web.syncer.status.running
            else {"HX-Trigger": "syncFinished"},
        )
