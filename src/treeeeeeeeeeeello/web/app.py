"""FastAPI app: server-rendered pages and HTMX partials over the local store.

Reads come from the mirror + local patches (eff_* views); every write goes
through LocalLayer into the append-only local_ops log. Nothing here can reach
Trello except the explicit, read-only "Sync now" action.

This module only assembles the app. Routes live in routes/<area>.py, and what
they share in deps.py.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
import traceback
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup

from .. import markdown
from ..config import AppConfig
from ..jobs import JobQueue, setup_logging
from ..local import LocalLayer, layer_is_current
from ..plugins import synthetic as plugin_synthetic
from ..schedule import Scheduler
from ..store import SchemaOutdated, Store, connect, ensure_schema
from . import live, routes, timefmt, views
from .deps import Web, is_htmx, log
from .metrics import Metrics
from .routes.live import describe_op
from .sync_runner import SyncRunner

HERE = Path(__file__).parent
QUIET_PATHS = ("/jobs/badge", "/sync/status", "/healthz", "/ops", "/metrics", "/procs")


class QuietPolls(logging.Filter):
    """Keep the server log readable: drop access lines for successful status polls."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args if isinstance(record.args, tuple) else ()
        path, status = (str(args[2]), args[4]) if len(args) >= 5 else ("", 0)
        polling = path.startswith(QUIET_PATHS) or (
            path.startswith("/jobs/") and path.split("?")[0].endswith(".json")
        )
        return not (polling and status in (200, 202))


LABEL_COLORS = {
    "green",
    "yellow",
    "orange",
    "red",
    "purple",
    "blue",
    "sky",
    "lime",
    "pink",
    "black",
}


KIND_ICONS = {"markdown": "📝", "image": "🖼", "pdf": "📄", "text": "⌨", "binary": "📦"}


def kind_icon(kind: str) -> str:
    return KIND_ICONS.get(kind, "📦")


def label_class(color: str | None) -> str:
    base = (color or "").split("_")[0]
    return f"lbl-{base}" if base in LABEL_COLORS else "lbl-none"


class VersionedStatic(StaticFiles):
    """Static files; a request carrying ?v=<content hash> (see static() in templates)
    is cached for a year as immutable: a changed file gets a new URL instead."""

    def file_response(
        self, full_path: Any, stat_result: Any, scope: Any, status_code: int = 200
    ) -> Response:
        response = super().file_response(full_path, stat_result, scope, status_code)
        if b"v=" in scope.get("query_string", b""):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
CANCEL_PATH = re.compile(
    r"/jobs/\d+/cancel"
)  # changes nothing in the store: allowed read-only
READ_ONLY_DETAIL = "read-only mode: this server does not change anything (restart without --read-only to edit)"


def create_app(
    config: AppConfig, env_file: Path = Path(".env"), read_only: bool = False
) -> FastAPI:
    if not config.db_path.exists():
        raise FileNotFoundError(
            f"no local store at {config.db_path}; run `treeeeeeeeeeeello fetch-all` first"
        )
    if read_only:
        # Never write, not even schema DDL: an outdated or never-opened store is refused.
        ensure_schema(config.db_path, allow_upgrade=False)
        probe = connect(config.db_path, read_only=True)
        try:
            if not layer_is_current(probe):
                raise SchemaOutdated(
                    "local edit layer not initialized or out of date; start once without --read-only"
                )
        finally:
            probe.close()
    else:
        # Schema setup happens once here; request connections skip DDL.
        with Store(config.db_path) as store:
            LocalLayer(store.conn)
            plugin_synthetic.seed_starters(store.conn)  # only if none exist yet

    hub = live.Hub(
        config.db_path,
        describe=lambda conn, row: describe_op(web, conn, row),
        tick_s=config.server_setting("live_tick_ms") / 1000,
        lease_ttl_s=config.server_setting("lease_ttl_s"),
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # Sync routes run in worker threads, truly in parallel (free-threaded Python):
        # more than AnyIO's default 40, so a burst of page loads doesn't queue.
        import anyio.to_thread

        anyio.to_thread.current_default_thread_limiter().total_tokens = int(
            config.server_setting("threads")
        )
        await hub.start()
        scheduler = None if read_only else Scheduler(config, jobs, syncer)
        if scheduler is not None:
            scheduler.start()
        try:
            yield
        finally:
            if scheduler is not None:
                await anyio.to_thread.run_sync(scheduler.stop)
            await hub.stop()

    app = FastAPI(
        title="treeeeeeeeeeeello",
        docs_url="/api/docs",
        redoc_url=None,
        lifespan=lifespan,
    )
    app.state.hub = hub
    app.state.config = config
    app.state.read_only = read_only

    metrics = Metrics()
    app.state.metrics = metrics

    @app.middleware("http")
    async def read_only_lock(request: Request, call_next):
        """Server-side lock: in read-only mode no mutating request reaches a route.
        Also times every request by route (for /ops and /metrics) and logs slow ones."""
        if (
            read_only
            and request.method not in SAFE_METHODS
            and not CANCEL_PATH.fullmatch(request.url.path)
        ):
            return JSONResponse({"detail": READ_ONLY_DETAIL}, status_code=403)
        metrics.begin()
        start = time.monotonic()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
        finally:
            ms = (time.monotonic() - start) * 1000
            route = getattr(request.scope.get("route"), "path", None) or (
                "/static/…" if request.url.path.startswith("/static/") else "(no route)"
            )
            metrics.record(request.method, route, status, ms)
            if ms > config.server_setting("slow_request_ms"):
                log.warning(
                    "slow request: %s %s took %.0f ms (status %d)",
                    request.method,
                    request.url.path,
                    ms,
                    status,
                )
        if request.method not in SAFE_METHODS:
            hub.poke()  # anything written to the op log goes out to live pages now, not at the next poll
        return response

    app.mount("/static", VersionedStatic(directory=HERE / "static"), name="static")
    # Pages and JSON compress well (a 655-card board: 264 kB of HTML). Sockets are not HTTP: untouched.
    app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=5)
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.globals.update(
        label_class=label_class,
        pretty=views.pretty,
        kind_icon=kind_icon,
        read_only=read_only,
    )
    static_versions: dict[str, tuple[float, str]] = {}

    def static_url(path: str) -> str:
        """/static/<path>?v=<content hash>: a changed file gets a new URL, so browsers
        never run yesterday's script after an upgrade (hashes cached per mtime)."""
        file = HERE / "static" / path
        try:
            mtime = file.stat().st_mtime
        except OSError:
            return f"/static/{path}"
        cached = static_versions.get(path)
        if cached is None or cached[0] != mtime:
            cached = (mtime, hashlib.sha1(file.read_bytes()).hexdigest()[:10])
            static_versions[path] = cached
        return f"/static/{path}?v={cached[1]}"

    templates.env.globals["static"] = static_url
    templates.env.filters["md"] = lambda text: Markup(markdown.render(text))
    templates.env.filters["plain"] = markdown.plain  # markdown as preview text
    templates.env.filters["ts"] = timefmt.ago  # exact timestamp + live "(… ago)"
    templates.env.filters["ts_exact"] = timefmt.exact  # just the timestamp
    templates.env.filters["age"] = timefmt.age  # just the live age, own column
    templates.env.filters["duration"] = timefmt.duration  # seconds → "1h 4m"
    templates.env.filters["trello_md"] = lambda text: Markup(
        markdown.render(text, trello=True)
    )
    syncer = SyncRunner(config, env_file)
    syncer.on_finished = lambda: hub.notify_all(
        {"type": "resync", "why": "the Trello mirror was synced"}
    )
    setup_logging(config.data_dir / "logs" / "server.log")
    logging.getLogger("uvicorn.access").addFilter(QuietPolls())
    jobs = JobQueue(config.db_path, read_only)
    app.state.jobs = jobs
    log.info(
        "server started (%s); jobs run in the background and are listed at /jobs",
        "read-only" if read_only else "read-write",
    )

    web = Web(
        config=config,
        env_file=env_file,
        read_only=read_only,
        hub=hub,
        jobs=jobs,
        syncer=syncer,
        metrics=metrics,
        templates=templates,
    )

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):
        """Every unexpected error is logged with a traceback and an id, and shown
        to the user (htmx: an error fragment; fetch/JSON callers: a detail)."""
        error_id = uuid.uuid4().hex[:8]
        log.error(
            "error %s on %s %s: %s: %s\n%s",
            error_id,
            request.method,
            request.url.path,
            type(exc).__name__,
            exc,
            "".join(traceback.format_exception(exc)),
        )
        metrics.error(
            error_id, request.method, request.url.path, f"{type(exc).__name__}: {exc}"
        )
        detail = f"{type(exc).__name__}: {exc} (error {error_id}; full traceback in the server log)"
        if (
            is_htmx(request)
            or "text/html" in request.headers.get("accept", "")
            and "json" not in request.url.path
        ):
            return web.render(
                request,
                "_error.html",
                status_code=500,
                detail=detail,
                error_id=error_id,
            )
        return JSONResponse({"detail": detail, "error_id": error_id}, status_code=500)

    for area in routes.AREAS:
        area.register(app, web)

    return app
