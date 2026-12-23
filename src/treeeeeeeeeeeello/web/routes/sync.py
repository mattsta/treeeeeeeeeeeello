"""Syncing the Trello mirror (read-only towards Trello), its progress, and the schedule."""

from __future__ import annotations

from typing import Annotated

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse

from ... import schedule
from ..deps import Web


def register(app: FastAPI, web: Web) -> None:
    @app.post("/sync", response_class=HTMLResponse)
    def start_sync(request: Request, full: Annotated[bool, Form()] = False):
        """Start a sync of every configured workspace."""
        web.syncer.start(full=full)
        return web.render(request, "_sync_status.html", sync=web.syncer.status)

    @app.get("/sync/status", response_class=HTMLResponse)
    def sync_status(request: Request):
        """How the current or last sync is doing."""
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

    @app.get("/schedule.json")
    def schedule_json():
        """Last and next automatic sync and backup, and the last failure of each."""
        return {**schedule.status(web.config), "read_only": web.read_only}

    @app.get("/schedule/badge", response_class=HTMLResponse)
    def schedule_badge(request: Request):
        """A warning in the top bar while an automatic sync or backup keeps failing."""
        return web.render(
            request, "_schedule_badge.html", schedule=schedule.status(web.config)
        )
