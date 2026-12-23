"""What every route module shares: the Web context, per-request connections, small helpers.

`create_app` builds one Web and hands it to each `routes/<area>.py`. A helper
belongs here only when more than one area uses it.
"""

from __future__ import annotations

import logging
import sqlite3
import time
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import unquote

from fastapi import Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

from .. import chat
from ..config import AppConfig
from ..embedding.profiles import default_profile
from ..embedding.profiles import from_config as embedding_profiles_from
from ..jobs import Job, JobQueue
from ..local import LocalError, LocalLayer
from ..plugins import cards as plugin_cards
from ..plugins import synthetic as plugin_synthetic
from ..store import connect
from . import live
from .metrics import Metrics
from .sync_runner import SyncRunner

log = logging.getLogger("treeeeeeeeeeeello.web")


def utcnow_minus(seconds: int) -> str:
    """The store's timestamp format, `seconds` ago (for "recent" comparisons)."""
    return (datetime.now(UTC) - timedelta(seconds=seconds)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


@dataclass
class Ctx:
    conn: sqlite3.Connection
    layer: LocalLayer


def get_ctx(request: Request) -> Iterator[Ctx]:
    """Per-request connection (no DDL) plus the local edit layer. In read-only
    mode the connection itself is opened read-only, so SQLite refuses writes."""
    state = request.app.state
    conn = connect(
        state.config.db_path, check_same_thread=False, read_only=state.read_only
    )
    name = unquote(request.headers.get("x-live-name", "")).strip()[:40]
    try:
        yield Ctx(
            conn,
            LocalLayer(
                conn,
                actor=f"web:{name}" if name else "web",
                init_schema=False,
                session=live_client(request),
            ),
        )
    finally:
        conn.close()


DB = Annotated[Ctx, Depends(get_ctx)]


def live_client(request: Request) -> str | None:
    """The live client id of the page making a request (see web/live.py), if any."""
    return request.headers.get("x-live-client", "")[:64] or None


def is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request") == "true"


def guard(fn):  # map domain errors to HTTP errors
    try:
        return fn()
    except (LookupError, LocalError) as exc:
        raise HTTPException(
            404 if isinstance(exc, LookupError) else 400, str(exc)
        ) from exc


@dataclass
class Web:
    """One running web app: its settings, background services, and shared helpers."""

    config: AppConfig
    env_file: Path
    read_only: bool
    hub: live.Hub
    jobs: JobQueue
    syncer: SyncRunner
    metrics: Metrics
    templates: Jinja2Templates

    def render(
        self,
        request: Request,
        template: str,
        /,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        **context: Any,
    ) -> HTMLResponse:
        """Positional-only template name, so templates may use any context key (e.g. `name`)."""
        return self.templates.TemplateResponse(
            request, template, context, status_code=status_code, headers=headers
        )

    def job_json(self, job: Job) -> JSONResponse:
        """A job-backed JSON endpoint: 200 + result when done, 202 + job while
        queued/running (the page polls /jobs/{id}.json), 500 + error if it failed."""
        if job.status == "done":
            return JSONResponse(job.result)
        if job.status == "failed":
            return JSONResponse(
                {"detail": job.error, "job": job.view()}, status_code=500
            )
        return JSONResponse(
            {"job": job.view(), "ahead": self.jobs.ahead_of(job)}, status_code=202
        )

    def job_partial(
        self, request: Request, job: Job, template: str, /, **extra: Any
    ) -> HTMLResponse:
        """A job-backed htmx fragment: the result when done; otherwise a progress
        fragment that re-requests itself every second (and shows failures)."""
        if job.status == "done":
            return self.render(request, template, **job.result, **extra)
        return self.render(
            request,
            "_job_wait.html",
            job=job.view(),
            ahead=self.jobs.ahead_of(job),
            url=str(request.url),
        )

    def snapshot(self, conn: sqlite3.Connection) -> str:
        """Identifies the card inputs a job saw: mirror + local edits. (Not stored vectors:
        a job that embeds new cards must not invalidate its own result.)"""
        seq, op = plugin_cards.input_snapshot(conn)
        return f"{seq}/{op}"

    def leased(self, request: Request, card_id: str, *fields: str) -> None:
        """Refuse an edit (409) touching a field another live page is editing."""
        try:
            self.hub.check(
                [f"card:{card_id}:{f}" for f in fields], live_client(request)
            )
        except live.Locked as exc:
            raise HTTPException(409, str(exc)) from exc

    def profiles_by_name(self) -> dict:
        return embedding_profiles_from(self.config)[1]

    def all_profiles(self) -> list:
        return list(embedding_profiles_from(self.config)[1].values())

    def submit_build(
        self, conn: sqlite3.Connection, name: str, force: bool = False
    ) -> Job:
        """Build a synthetic board as a job; the page shows its progress and reloads when done.
        One that asks a chat model runs in the model lane."""
        toml = next(
            (
                d["toml"]
                for d in plugin_synthetic.definitions(conn)
                if d["name"] == name
            ),
            "",
        )
        kind = "categorize" if tomllib.loads(toml).get("classify") else "build"
        return self.jobs.submit(
            kind,
            f"build|{name}|{self.snapshot(conn)}|{time.time() if force else ''}",
            f"build synthetic board {name!r}",
            lambda jc: {
                "build": plugin_synthetic.build(
                    jc.conn,
                    name,
                    embedding=default_profile(self.config),
                    chat=chat.from_config(self.config, self.env_file),
                    profiles=self.profiles_by_name(),
                    progress=jc.progress,
                )
            },
            {"name": name},
        )
