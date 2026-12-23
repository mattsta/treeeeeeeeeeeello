"""FastAPI app: server-rendered pages and HTMX partials over the local store.

Reads come from the mirror + local patches (eff_* views); every write goes
through LocalLayer into the append-only local_ops log. Nothing here can reach
Trello except the explicit, read-only "Sync now" action.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
import tomllib
import traceback
import uuid
from collections import Counter, OrderedDict
from collections.abc import Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote, unquote

from fastapi import (
    Depends,
    FastAPI,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
    WebSocket,
)
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup

from .. import attachments, chat, highlight, markdown, procs, query, refs
from .. import report as reports
from ..config import AppConfig
from ..embedding.profiles import default_profile
from ..embedding.profiles import from_config as embedding_profiles_from
from ..jobs import Job, JobQueue, setup_logging
from ..local import LocalError, LocalLayer
from ..models import calls as model_calls
from ..plugins import cards as plugin_cards
from ..plugins import curation, evaluation, explore, semantic, subdocs, sweep
from ..plugins import runner as plugin_runner
from ..plugins import synthetic as plugin_synthetic
from ..plugins.base import PluginError
from ..plugins.pins import PinError
from ..plugins.vectors import ALL_TEMPLATES, DEFAULT_TEMPLATE
from ..store import SchemaOutdated, Store, connect, ensure_schema
from . import live, runner, timefmt, views
from .metrics import Metrics, prometheus
from .sync_runner import SyncRunner

HERE = Path(__file__).parent
log = logging.getLogger("treeeeeeeeeeeello.web")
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


def utcnow_minus(seconds: int) -> str:
    """The store's timestamp format, `seconds` ago (for "recent" comparisons)."""
    return (datetime.now(UTC) - timedelta(seconds=seconds)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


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


def live_client(request: Request) -> str | None:
    """The live client id of the page making a request (see web/live.py), if any."""
    return request.headers.get("x-live-client", "")[:64] or None


SIMILAR_TTL_S = (
    3600  # similar cards are recomputed after this, or when the card itself changes
)
SIMILAR_KEPT = 5000  # cards whose similar-cards result is remembered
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
            if not probe.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'local_changes'"
            ).fetchone():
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
        describe=lambda conn, row: describe_op(conn, row),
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
        try:
            yield
        finally:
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
            return render(
                request,
                "_error.html",
                status_code=500,
                detail=detail,
                error_id=error_id,
            )
        return JSONResponse({"detail": detail, "error_id": error_id}, status_code=500)

    def job_json(job: Job) -> JSONResponse:
        """A job-backed JSON endpoint: 200 + result when done, 202 + job while
        queued/running (the page polls /jobs/{id}.json), 500 + error if it failed."""
        if job.status == "done":
            return JSONResponse(job.result)
        if job.status == "failed":
            return JSONResponse(
                {"detail": job.error, "job": job.view()}, status_code=500
            )
        return JSONResponse(
            {"job": job.view(), "ahead": jobs.ahead_of(job)}, status_code=202
        )

    def job_partial(
        request: Request, job: Job, template: str, /, **extra: Any
    ) -> HTMLResponse:
        """A job-backed htmx fragment: the result when done; otherwise a progress
        fragment that re-requests itself every second (and shows failures)."""
        if job.status == "done":
            return render(request, template, **job.result, **extra)
        return render(
            request,
            "_job_wait.html",
            job=job.view(),
            ahead=jobs.ahead_of(job),
            url=str(request.url),
        )

    def snapshot(conn: sqlite3.Connection) -> str:
        """Identifies the card inputs a job saw: mirror + local edits. (Not stored vectors:
        a job that embeds new cards must not invalidate its own result.)"""
        seq, op = plugin_cards.input_snapshot(conn)
        return f"{seq}/{op}"

    # --- jobs ------------------------------------------------------------------------------

    @app.get("/jobs", response_class=HTMLResponse)
    def jobs_page(request: Request):
        page = "_jobs_table.html" if is_htmx(request) else "jobs.html"
        return render(
            request, page, jobs=[j.view() for j in jobs.recent()], sync=syncer.status
        )

    @app.websocket("/live")
    async def live_socket(ws: WebSocket):
        await hub.serve(ws)

    @app.get("/debug/threads", response_class=Response)
    def debug_threads():
        """Every thread's current stack, grouped by identical stacks (most common first):
        what the server is busy with right now."""
        import sys
        import threading as th
        from collections import Counter

        names = {t.ident: t.name for t in th.enumerate()}
        stacks: Counter = Counter()
        for ident, frame in sys._current_frames().items():
            lines = traceback.format_stack(frame, limit=12)
            short = "".join(
                line
                for line in lines
                if "/treeeeeeeeeeeello/" in line or "sqlite" in line or "jinja" in line
            )
            stacks[(names.get(ident, "?").split("_")[0], short or lines[-1])] += 1
        out = [f"{n} × {name}\n{stack}" for (name, stack), n in stacks.most_common()]
        return Response("\n".join(out), media_type="text/plain")

    @app.get("/live/status.json")
    def live_status():
        return hub.status()

    # --- operator view: /ops and /metrics ---------------------------------------------

    def db_stats(conn: sqlite3.Connection) -> dict[str, Any]:
        path = config.db_path
        wal = Path(f"{path}-wal")
        pages, free, page_size = (
            conn.execute(f"PRAGMA {p}").fetchone()[0]
            for p in ("page_count", "freelist_count", "page_size")
        )
        return {
            "file_mb": round(path.stat().st_size / 1e6, 1),
            "wal_mb": round(wal.stat().st_size / 1e6, 1) if wal.exists() else 0.0,
            "pages": pages,
            "free_pages": free,
            "page_size": page_size,
            "op_log": conn.execute("SELECT count(*) FROM local_ops").fetchone()[0],
            "local_patches": conn.execute(
                "SELECT count(*) FROM local_patches"
            ).fetchone()[0],
            "cards": conn.execute(
                "SELECT count(*) FROM cards WHERE deleted = 0"
            ).fetchone()[0],
        }

    def jobs_stats() -> dict[str, Any]:
        recent = jobs.recent(200)
        by_status = Counter(j.status for j in recent)
        running = next((j for j in recent if j.status == "running"), None)
        return {
            "queued": by_status.get("queued", 0),
            "running": by_status.get("running", 0),
            "failed_recent": by_status.get("failed", 0),
            "done_recent": by_status.get("done", 0),
            "running_title": running.title if running else None,
            **{f"queued_{lane}": v["queued"] for lane, v in jobs.lanes().items()},
            "lanes": jobs.lanes(),
            "running_for_s": round(
                time.time() - datetime.fromisoformat(running.started_at).timestamp()
            )
            if running and running.started_at
            else None,
        }

    def ops_view(conn: sqlite3.Connection) -> dict[str, Any]:
        return {
            "requests": metrics.view(),
            "live": hub.metrics(),
            "db": db_stats(conn),
            "jobs": jobs_stats(),
            "read_only": read_only,
            "pid": os.getpid(),
            "threads": int(config.server_setting("threads")),
        }

    @app.get("/ops", response_class=HTMLResponse)
    def ops_page(request: Request, ctx: DB):
        page = "_ops_panel.html" if is_htmx(request) else "ops.html"
        return render(
            request, page, ops=ops_view(ctx.conn), profiles=sorted(profiles_by_name())
        )

    def ops_action_job(action: str) -> Job:
        """The work behind one /ops button, as a visible, logged job."""
        from .. import doctor
        from ..embedding import server as embed_server
        from ..store import backup_to

        profiles = profiles_by_name()
        if action == "doctor":

            def run_doctor(jc):
                jc.progress(
                    "checking store, local edits, sync, disk, processes, models"
                )
                checks = doctor.run(
                    config,
                    ports=[*(p.port for p in profiles.values())],
                    env_file=env_file,
                )
                app.state.last_doctor = {
                    "at": utcnow_minus(0),
                    "status": doctor.worst(checks),
                    "checks": doctor.as_dicts(checks),
                }
                return {"status": app.state.last_doctor["status"]}

            return jobs.submit(
                "ops",
                f"ops|doctor|{time.time()}",
                "health checks (doctor)",
                run_doctor,
                {},
            )
        if action == "checkpoint":

            def checkpoint(_jc):
                conn = connect(config.db_path, check_same_thread=False)
                try:
                    busy, frames, done = conn.execute(
                        "PRAGMA wal_checkpoint(TRUNCATE)"
                    ).fetchone()
                finally:
                    conn.close()
                return {"busy": busy, "wal_frames": frames, "checkpointed": done}

            return jobs.submit(
                "ops",
                f"ops|checkpoint|{time.time()}",
                "checkpoint the write-ahead log",
                checkpoint,
                {},
            )
        if action == "backup":
            dest = config.data_dir / "backups" / utcnow_minus(0).replace(":", "")

            def backup(jc):
                jc.progress(f"copying the store and attachments to {dest}")
                target, files = backup_to(config.db_path, config.attachments_dir, dest)
                return {"store": str(target), "attachment_files": files}

            return jobs.submit(
                "ops",
                f"ops|backup|{dest}",
                f"backup to {dest}",
                backup,
                {"dest": str(dest)},
            )
        if action == "rebuild":

            def rebuild(jc):
                names = [d["name"] for d in plugin_synthetic.definitions(jc.conn)]
                for i, name in enumerate(names):
                    jc.progress(f"building {name!r}", i, len(names))
                    plugin_synthetic.build(
                        jc.conn,
                        name,
                        embedding=default_profile(config),
                        chat=chat.from_config(config, env_file),
                        profiles=profiles,
                        progress=jc.progress,
                    )
                return {"boards": len(names)}

            return jobs.submit(
                "ops",
                f"ops|rebuild|{time.time()}",
                "rebuild every synthetic board",
                rebuild,
                {},
            )
        kind, _, name = action.partition(":")
        if kind in ("embed-start", "embed-stop") and name in profiles:
            profile = profiles[name]
            if kind == "embed-start":
                return jobs.submit(
                    "ops",
                    f"ops|{action}|{time.time()}",
                    f"start embedding server {name}",
                    lambda jc: {"pid": embed_server.start(config.data_dir, profile)},
                    {},
                )
            return jobs.submit(
                "ops",
                f"ops|{action}|{time.time()}",
                f"stop embedding server {name}",
                lambda jc: {"stopped": embed_server.stop(config.data_dir, profile)},
                {},
            )
        raise HTTPException(404, f"no ops action {action!r}")

    @app.post("/ops/{action}", response_class=HTMLResponse)
    def ops_action(request: Request, action: str):
        job = ops_action_job(action)
        log.info("ops action %s started from the web UI (job #%d)", action, job.id)
        return render(
            request,
            "_job_poll.html",
            job=job.view(),
            ahead=jobs.ahead_of(job),
            reload=False,
        )

    @app.get("/ops/doctor", response_class=HTMLResponse)
    def ops_doctor(request: Request):
        return render(
            request, "_ops_doctor.html", doctor=getattr(app.state, "last_doctor", None)
        )

    @app.get("/ops.json")
    def ops_json(ctx: DB):
        return ops_view(ctx.conn)

    @app.get("/metrics")
    def prometheus_metrics(ctx: DB):
        view = ops_view(ctx.conn)
        return Response(
            prometheus(
                view["requests"],
                view["live"],
                view["db"],
                {k: v for k, v in view["jobs"].items() if isinstance(v, int)},
            ),
            media_type="text/plain; version=0.0.4",
        )

    # --- sources: Trello and imported (TIX, docs/INTERCHANGE.md) ------------------------------

    def upload_document(upload_id: str) -> tuple[dict, dict, Path]:
        """(meta, TIX document, base folder) of a kept upload, converted by its adapter."""
        from ..interchange import adapters as tix_adapters
        from ..interchange import load as tix_load
        from ..interchange import sources as tix_sources

        meta, path = tix_sources.upload(config.data_dir, upload_id)
        if meta["adapter"] == "tix":
            return meta, tix_load(path), path.parent
        adapter = tix_adapters.get(meta["adapter"], config)
        return (
            meta,
            adapter.convert(path, meta.get("options") or {}),
            (path if path.is_dir() else path.parent),
        )

    @app.get("/sources", response_class=HTMLResponse)
    def sources_page(request: Request, ctx: DB):
        from ..interchange import adapters as tix_adapters
        from ..interchange import sources as tix_sources

        return render(
            request,
            "sources.html",
            sources=tix_sources.sources(ctx.conn),
            uploads=tix_sources.uploads(config.data_dir),
            adapters=sorted(
                tix_adapters.all_adapters(config).values(), key=lambda a: a.name
            ),
        )

    @app.post("/sources/upload", response_class=HTMLResponse)
    async def sources_upload(
        request: Request,
        file: UploadFile,
        adapter: Annotated[str, Form()] = "tix",
        options: Annotated[str, Form()] = "",
    ):
        """Keep the file, then preview what importing it would do (a job)."""
        from ..interchange import sources as tix_sources

        parsed = dict(
            line.split("=", 1)
            for line in options.replace(",", "\n").splitlines()
            if "=" in line
        )
        parsed = {k.strip(): v.strip() for k, v in parsed.items()}
        payload = await file.read()
        try:
            meta = tix_sources.save_upload(
                config.data_dir, file.filename or "upload", payload, adapter, parsed
            )
        except (tix_sources.UploadError, OSError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        log.info("upload %s kept for import (%s)", meta["id"], adapter)
        return render(request, "_source_preview_wait.html", upload=meta)

    @app.get("/sources/preview/{upload_id}", response_class=HTMLResponse)
    def sources_preview(request: Request, upload_id: str):
        """A dry run of importing an upload: what would be added, changed, removed."""
        from ..interchange import importer

        def work(jc):
            jc.progress("converting and validating")
            meta, doc, base = upload_document(upload_id)
            jc.progress("comparing with the store")
            with Store(config.db_path) as store:
                result = importer.import_document(
                    store, doc, config.data_dir, base, dry_run=True
                )
            return {"preview": result, "upload": meta}

        job = jobs.submit(
            "preview",
            f"preview|{upload_id}|{snapshot_now()}",
            f"import preview of {upload_id}",
            work,
            {"upload": upload_id},
        )
        if job.status == "failed":
            return render(
                request, "_source_result.html", error=job.error, upload_id=upload_id
            )
        return job_partial(
            request,
            job,
            "_source_result.html",
            upload_id=upload_id,
            error=None,
            imported=False,
        )

    @app.post("/sources/import/{upload_id}", response_class=HTMLResponse)
    def sources_import(request: Request, upload_id: str):
        """Import an upload (again): one audited run, under the sync lock."""
        from ..interchange import importer

        def work(jc):
            jc.progress("converting and validating")
            meta, doc, base = upload_document(upload_id)
            jc.progress("importing")
            with Store(config.db_path) as store, store.sync_lock():
                result = importer.import_document(store, doc, config.data_dir, base)
            hub.notify_all(
                {
                    "type": "resync",
                    "why": f"boards imported from {result['source']['name']}",
                }
            )
            return {"preview": result, "upload": meta}

        job = jobs.submit(
            "import",
            f"import|{upload_id}|{time.time()}",
            f"import {upload_id}",
            work,
            {"upload": upload_id},
        )
        return render(
            request, "_source_import_wait.html", job=job.view(), upload_id=upload_id
        )

    @app.get("/sources/imported/{job_id}", response_class=HTMLResponse)
    def sources_imported(request: Request, job_id: int):
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(
                404,
                "that import job is no longer in memory; see Sources for the result",
            )
        if job.status == "failed":
            return render(
                request,
                "_source_result.html",
                error=job.error,
                upload_id=job.params.get("upload"),
            )
        return job_partial(
            request,
            job,
            "_source_result.html",
            upload_id=job.params.get("upload"),
            error=None,
            imported=True,
        )

    def snapshot_now() -> str:
        conn = connect(config.db_path, read_only=True)
        try:
            return snapshot(conn)
        finally:
            conn.close()

    @app.get("/procs", response_class=HTMLResponse)
    def procs_fragment(request: Request):
        ports = [
            request.url.port or 8421,
            *(p.port for p in embedding_profiles_from(config)[1].values()),
        ]
        rows, strays = procs.summary(ports)
        return render(
            request,
            "_procs_table.html",
            procs=rows,
            orphans=strays,
            registry=procs.registry_dir(),
        )

    @app.post("/procs/{name}/stop", response_class=HTMLResponse)
    def procs_stop(request: Request, name: str):
        proc = procs.get(name)
        if proc is not None and proc.pid == os.getpid():
            raise HTTPException(
                400,
                "this is the server you are using; stop it from its terminal or "
                f"`treeeeeeeeeeeello procs stop {name}`",
            )
        log.info("stopping %s from the web UI", name)
        procs.stop(name)
        return procs_fragment(request)

    @app.get("/jobs/badge", response_class=HTMLResponse)
    def jobs_badge(request: Request):
        active = jobs.active()
        running = next((j for j in active if j.status == "running"), None)
        failed = [
            j
            for j in jobs.recent(20)
            if j.status == "failed"
            and j.finished_at
            and j.finished_at >= utcnow_minus(600)
        ]
        return render(
            request,
            "_jobs_badge.html",
            running=running.view() if running else None,
            queued=sum(1 for j in active if j.status == "queued"),
            failed=len(failed),
            sync_running=syncer.status.running,
        )

    @app.get("/jobs/{job_id}.json")
    def job_status(job_id: int):
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(
                404, f"no job #{job_id} (the server keeps the most recent jobs only)"
            )
        return JSONResponse({**job.view(steps=True), "ahead": jobs.ahead_of(job)})

    @app.post("/jobs/{job_id}/cancel")
    def job_cancel(
        request: Request, job_id: int, why: str = "cancelled from the web UI"
    ):
        job = jobs.cancel(job_id, why)
        if job is None:
            raise HTTPException(404, f"no job #{job_id}")
        if is_htmx(request):
            return Response(status_code=204, headers={"HX-Trigger": "jobsChanged"})
        return JSONResponse(job.view())

    @app.get("/jobs/{job_id}/progress", response_class=HTMLResponse)
    def job_progress(request: Request, job_id: int, reload: bool = False):
        """Self-refreshing progress fragment; with ?reload=1 the page reloads when the job is done."""
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(
                404, f"no job #{job_id} (the server keeps the most recent jobs only)"
            )
        headers = {"HX-Refresh": "true"} if reload and job.status == "done" else None
        return render(
            request,
            "_job_poll.html",
            job=job.view(),
            ahead=jobs.ahead_of(job),
            reload=reload,
            headers=headers,
        )

    @app.get("/jobs/{job_id}", response_class=HTMLResponse)
    def job_page(request: Request, job_id: int):
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(
                404, f"no job #{job_id} (the server keeps the most recent jobs only)"
            )
        page = "_job_detail.html" if is_htmx(request) else "job.html"
        return render(request, page, job=job.view(steps=True), ahead=jobs.ahead_of(job))

    def render(
        request: Request,
        template: str,
        /,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        **context: Any,
    ) -> HTMLResponse:
        """Positional-only template name, so templates may use any context key (e.g. `name`)."""
        return templates.TemplateResponse(
            request, template, context, status_code=status_code, headers=headers
        )

    def is_htmx(request: Request) -> bool:
        return request.headers.get("hx-request") == "true"

    def card_update(
        request: Request, ctx: Ctx, card_id: str, relayout: bool = False
    ) -> HTMLResponse:
        """Re-rendered panel plus the board tile swapped out-of-band. `relayout`
        also re-fetches the columns (the card changed list or visibility)."""
        return render(
            request,
            "_card_update.html",
            card=views.card_panel(ctx.conn, ctx.layer, card_id),
            tile=views.card_tile(ctx.conn, card_id),
            headers={
                "HX-Trigger": "localChanged, boardChanged"
                if relayout
                else "localChanged"
            },
        )

    def leased(request: Request, card_id: str, *fields: str) -> None:
        """Refuse an edit (409) touching a field another live page is editing."""
        try:
            hub.check([f"card:{card_id}:{f}" for f in fields], live_client(request))
        except live.Locked as exc:
            raise HTTPException(409, str(exc)) from exc

    def describe_op(
        conn: sqlite3.Connection, row: sqlite3.Row
    ) -> list[tuple[list[str], dict]]:
        """One op-log row → the live message for the card it changed: what happened,
        where the card now sits (the card it follows), and its re-rendered tile."""
        op, kind, target = row["op"], row["kind"], row["target_id"]
        payload = json.loads(row["payload"])
        what = None
        if op == "revert":
            original = conn.execute(
                "SELECT kind, target_id FROM local_ops WHERE id = ?",
                (payload["op_id"],),
            ).fetchone()
            if original is None:
                return []
            kind, target, what = original["kind"], original["target_id"], "reverted"
        if kind == "check_item":
            found = conn.execute(
                "SELECT card_id FROM check_items WHERE id = ?", (target,)
            ).fetchone()
            if found is None:
                return []
            card_id, what = found[0], what or "checked"
        elif kind == "card":
            card_id = target
        else:
            return []
        if what is None:
            fields = set(payload)
            what = {"create_card": "created", "note": "noted"}.get(op) or (
                "moved"
                if fields & {"list_id", "pos"}
                else ("archived" if payload.get("closed") else "unarchived")
                if "closed" in fields
                else "edited"
            )
        card = conn.execute(
            "SELECT id, board_id, list_id, closed, pos FROM eff_cards WHERE id = ?",
            (card_id,),
        ).fetchone()
        # sqlite3.Row has no .get, and stores from before live boards lack the column
        session = dict(row).get("session")
        actor = row["actor"]
        name = (
            actor.split(":", 1)[1]
            if actor.startswith("web:")
            else ("CLI" if actor == "cli" else actor)
        )
        by = {"client": session, "name": name, "colour": live.colour_for(name)}
        if session and (client := hub.clients.get(session)) is not None:
            by = client.who()
        message: dict[str, Any] = {
            "type": "op",
            "what": what,
            "card": card_id,
            "by": by,
            "fields": sorted(payload) if op == "update" else [],
            "board": card["board_id"] if card else row["board_id"],
        }
        if card is None:  # a reset local card no longer exists
            message |= {
                "visible": False,
                "tile": None,
                "list": None,
                "after": None,
                "closed": True,
            }
        else:
            after = None
            if not card["closed"]:
                prev = conn.execute(
                    "SELECT id FROM eff_cards WHERE list_id = ? AND closed = 0 AND pos < ?"
                    " ORDER BY pos DESC LIMIT 1",
                    (card["list_id"], card["pos"]),
                ).fetchone()
                after = prev[0] if prev else None
            tile = templates.get_template("_card_tile.html").render(
                card=views.card_tile(conn, card_id)
            )
            message |= {
                "visible": not card["closed"],
                "closed": bool(card["closed"]),
                "tile": tile,
                "list": card["list_id"],
                "after": after,
            }
        return [([f"board:{message['board']}", f"card:{card_id}"], message)]

    def guard(fn):  # map domain errors to HTTP errors
        try:
            return fn()
        except (LookupError, LocalError) as exc:
            raise HTTPException(
                404 if isinstance(exc, LookupError) else 400, str(exc)
            ) from exc

    # --- pages -----------------------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request, ctx: DB):
        return render(
            request,
            "index.html",
            workspaces=views.workspaces_with_boards(ctx.conn),
            synthetic=plugin_synthetic.definitions(ctx.conn),
            sync=syncer.status,
        )

    # --- synthetic workspaces (derived, read-only placements) ---------------------------

    def synthetic_editor(
        request: Request,
        name: str,
        text: str,
        error: str | None = None,
        is_new: bool = False,
        status_code: int = 200,
    ) -> HTMLResponse:
        return render(
            request,
            "synthetic_edit.html",
            name=name,
            text=text,
            error=error,
            is_new=is_new,
            plugins=list(plugin_runner.registry().values()),
            status_code=status_code,
        )

    @app.get("/synthetic/new", response_class=HTMLResponse)
    def synthetic_new(request: Request):
        return synthetic_editor(request, "", plugin_synthetic.EXAMPLE, is_new=True)

    @app.get("/s/{name}/edit", response_class=HTMLResponse)
    def synthetic_edit(request: Request, ctx: DB, name: str):
        known = {d["name"]: d for d in plugin_synthetic.definitions(ctx.conn)}
        if name not in known:
            raise HTTPException(404, f"no synthetic workspace {name!r}")
        return synthetic_editor(request, name, known[name]["toml"])

    @app.post("/synthetic", response_class=HTMLResponse)
    def synthetic_save(
        request: Request,
        ctx: DB,
        name: Annotated[str, Form()],
        text: Annotated[str, Form()],
        is_new: Annotated[bool, Form()] = False,
    ):
        """Validate and store a definition; errors re-render the editor inline."""
        name = name.strip()
        if not name:
            return synthetic_editor(
                request, name, text, "Give the workspace a name.", is_new
            )
        try:
            plugin_synthetic.define(ctx.conn, name, text)
        except PluginError as exc:
            return synthetic_editor(request, name, text, str(exc), is_new)
        return Response(status_code=204, headers={"HX-Redirect": f"/s/{quote(name)}"})

    @app.get("/s/{name}", response_class=HTMLResponse)
    def synthetic_board(request: Request, ctx: DB, name: str):
        """Opening a synthetic board rebuilds it first if its definition or the
        boards changed since the last build (lazy; read-only mode never writes)."""
        known = {d["name"]: d for d in plugin_synthetic.definitions(ctx.conn)}
        if name not in known:
            raise HTTPException(404, f"no synthetic workspace {name!r}")
        verdict = plugin_synthetic.freshness(ctx.conn, name)
        job = None
        if verdict.get("stale") and not read_only:
            job = submit_build(ctx.conn, name)
            if job.status == "done":  # built already by an earlier identical job
                verdict = plugin_synthetic.freshness(ctx.conn, name)
                job = None
            elif job.status == "failed":
                verdict = {"stale": True, "why": f"build failed: {job.error}"}
        build, columns = views.synthetic_columns(ctx.conn, name)
        try:
            parsed = plugin_synthetic.parse(name, known[name]["toml"])
            origin = {
                "explore": parsed.explore,
                "snapshot": parsed.snapshot,
                "mode": "snapshot"
                if parsed.group_by == "fixed"
                else "live"
                if parsed.explore
                else None,
            }
        except PluginError:
            origin = {"explore": None, "snapshot": None, "mode": None}
        return render(
            request,
            "synthetic.html",
            definition=known[name],
            build=build,
            columns=columns,
            verdict=verdict,
            job=job.view() if job else None,
            origin=origin,
            pinnable=plugin_synthetic.can_pin(known[name]["toml"]),
        )

    def submit_build(conn: sqlite3.Connection, name: str, force: bool = False) -> Job:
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
        return jobs.submit(
            kind,
            f"build|{name}|{snapshot(conn)}|{time.time() if force else ''}",
            f"build synthetic board {name!r}",
            lambda jc: {
                "build": plugin_synthetic.build(
                    jc.conn,
                    name,
                    embedding=default_profile(config),
                    chat=chat.from_config(config, env_file),
                    profiles=profiles_by_name(),
                    progress=jc.progress,
                )
            },
            {"name": name},
        )

    @app.post("/s/{name}/build")
    def synthetic_rebuild(ctx: DB, name: str):
        submit_build(ctx.conn, name, force=True)
        return Response(status_code=204, headers={"HX-Redirect": f"/s/{quote(name)}"})

    # --- curating snapshot boards ---------------------------------------------------------

    def announce_board_change(request: Request, name: str, what: str) -> None:
        """Tell everyone viewing a synthetic board that its topics changed, and by whom."""
        who = unquote(request.headers.get("x-live-name", "")).strip() or "someone"
        hub.notify_room(
            f"synthetic:{name}",
            {
                "type": "board_changed",
                "room": f"synthetic:{name}",
                "by": {"client": live_client(request), "name": who},
                "what": what,
            },
        )

    @app.post("/s/{name}/pin")
    def synthetic_pin(
        request: Request,
        ctx: DB,
        name: str,
        card: Annotated[str, Form()],
        to: Annotated[str | None, Form()] = None,
    ):
        """Pin a card to a column of a rule-defined board; without `to`, unpin it."""
        try:
            pinned = plugin_synthetic.pin(ctx.conn, name, card, to, ctx.layer.actor)
        except PinError as exc:
            raise HTTPException(400, str(exc)) from exc
        log.info("pin on %r: card %s → %s", name, card, pinned or "(as the rules say)")
        announce_board_change(
            request,
            name,
            f"pinned a card to “{pinned}”" if pinned else "unpinned a card",
        )
        return Response(status_code=204)

    @app.post("/s/{name}/curate")
    def synthetic_curate(
        request: Request,
        ctx: DB,
        name: str,
        op: Annotated[str, Form()],
        group: Annotated[str | None, Form()] = None,
        into: Annotated[str | None, Form()] = None,
        card: Annotated[str | None, Form()] = None,
        to: Annotated[str | None, Form()] = None,
        index: Annotated[int | None, Form()] = None,
        cards: Annotated[list[str] | None, Form()] = None,
        new_name: Annotated[str | None, Form(alias="name")] = None,
    ):
        """One curation step (rename, merge, split, move) = a new definition version.
        Moves keep the page as it is (the tile already moved); the others reload it."""
        args = {
            k: v
            for k, v in (
                ("group", group),
                ("into", into),
                ("card", card),
                ("to", to),
                ("index", index),
                ("cards", cards),
                ("name", new_name),
            )
            if v is not None
        }
        try:
            version = curation.apply(ctx.conn, name, op, **args)
        except (curation.CurationError, PluginError, KeyError) as exc:
            raise HTTPException(400, f"{exc}") from exc
        log.info("curated %r: %s %s → version %d", name, op, args, version)
        what = {
            "rename": f"renamed “{group}” to “{new_name}”",
            "merge": f"merged “{group}” into “{into}”",
            "move": f"moved a card to “{to}”",
            "split": f"split cards into “{new_name}”",
        }.get(op, op)
        announce_board_change(request, name, what)
        headers = {"HX-Trigger": "curated"} if op == "move" else {"HX-Refresh": "true"}
        return Response(status_code=204, headers=headers)

    @app.post("/s/{name}/restore/{definition_id}")
    def synthetic_restore(request: Request, ctx: DB, name: str, definition_id: int):
        try:
            curation.restore(ctx.conn, name, definition_id)
        except curation.CurationError as exc:
            raise HTTPException(404, str(exc)) from exc
        announce_board_change(request, name, "restored an earlier version")
        return Response(status_code=204, headers={"HX-Refresh": "true"})

    @app.get("/s/{name}/history", response_class=HTMLResponse)
    def synthetic_history(request: Request, ctx: DB, name: str):
        return render(
            request,
            "_curation_history.html",
            name=name,
            history=curation.history(ctx.conn, name),
        )

    @app.get("/s/{name}/compare", response_class=HTMLResponse)
    def synthetic_compare(request: Request, ctx: DB, name: str):
        try:
            result = curation.compare(ctx.conn, name)
        except (curation.CurationError, PluginError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return render(request, "synthetic_compare.html", c=result, name=name)

    @app.post("/s/{name}/compare/embed", response_class=HTMLResponse)
    def synthetic_compare_embed(request: Request, ctx: DB, name: str):
        """Compute the missing vectors of cards new since the snapshot (a visible job)."""
        result = curation.compare(ctx.conn, name)
        profile = profiles_by_name().get(result["profile"])
        if profile is None:
            raise HTTPException(404, f"no embedding profile {result['profile']!r}")
        missing = result["without_vector"]
        template = result["template"]

        def work(jc):
            cards = plugin_cards.load_by_ids(jc.conn, missing)
            from ..plugins.vectors import Embedder

            ids = Embedder(
                profile, jc.conn, label=f"compare {name}", progress=jc.progress
            ).embed_cards(cards, template, "clustering", skip_over_length=True)
            return {"embedded": len(ids)}

        job = jobs.submit(
            "embed",
            f"compare-embed|{name}|{len(missing)}|{snapshot(ctx.conn)}",
            f"vectors for {len(missing)} new cards on {name!r} ({profile.name} {template})",
            work,
            {"board": name, "cards": len(missing)},
        )
        return render(
            request,
            "_job_poll.html",
            job=job.view(),
            ahead=jobs.ahead_of(job),
            reload=True,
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
        filters = views.BoardFilters(q, label, member, status)
        header = guard(lambda: views.board_header(ctx.conn, board_id))
        return render(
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
        filters = views.BoardFilters(q, label, member, status)
        url = f"/b/{board_id}" + (f"?{filters.as_query()}" if filters.active else "")
        return render(
            request,
            "_columns.html",
            board={"id": board_id},
            filters=filters,
            columns=views.board_columns(ctx.conn, board_id, filters),
            headers={"HX-Replace-Url": url},
        )

    @app.get("/c/{card_id}", response_class=HTMLResponse)
    def card(request: Request, ctx: DB, card_id: str):
        detail = guard(lambda: views.card_panel(ctx.conn, ctx.layer, card_id))
        return render(
            request,
            "_card_panel.html" if is_htmx(request) else "card.html",
            card=detail,
        )

    # --- attachments (local files only) -----------------------------------------------

    @app.get("/a/{attachment_id}", response_class=HTMLResponse)
    def attachment_viewer(request: Request, ctx: DB, attachment_id: str):
        view = guard(
            lambda: views.attachment_view(ctx.conn, config.data_dir, attachment_id)
        )
        return render(
            request, "_viewer.html" if is_htmx(request) else "viewer.html", v=view
        )

    @app.get("/a/{attachment_id}/raw")
    def attachment_raw(ctx: DB, attachment_id: str):
        att = guard(lambda: attachments.get(ctx.conn, attachment_id))
        try:
            path = attachments.local_file(config.data_dir, att)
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
            source = attachments.read_text(attachments.local_file(config.data_dir, att))
        except (FileNotFoundError, PermissionError, ValueError) as exc:
            raise HTTPException(404, str(exc)) from exc
        return render(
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
        return Response(
            highlight.stylesheet(),
            media_type="text/css",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    # --- reports ---------------------------------------------------------------------

    def report_scope(
        ctx: Ctx, workspace: str | None, board: str | None
    ) -> reports.Scope:
        try:
            return reports.scope(ctx.conn, workspace or None, board or None)
        except (reports.ReportError, refs.RefError) as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get("/report", response_class=HTMLResponse)
    def report_page(
        request: Request,
        ctx: DB,
        workspace: str | None = None,
        board: str | None = None,
        grain: str = "month",
    ):
        sc = report_scope(ctx, workspace, board)
        try:
            data = reports.build(ctx.conn, sc, grain)
        except reports.ReportError as exc:
            raise HTTPException(400, str(exc)) from exc
        return render(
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
    ):
        sc = report_scope(ctx, workspace, board)
        cards = report_cards_for(ctx, sc, metric)
        list_name = None
        if metric.startswith("list:"):
            row = ctx.conn.execute(
                "SELECT name FROM lists WHERE id = ?", (metric[5:],)
            ).fetchone()
            list_name = row[0] if row else None
        return render(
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
    ):
        import csv
        import io

        sc = report_scope(ctx, workspace, board)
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

    @app.get("/audit", response_class=HTMLResponse)
    def audit(request: Request, ctx: DB):
        return render(request, "audit.html", **views.audit(ctx.conn, ctx.layer))

    # --- observability: model calls, plugin runs, embedding profiles --------------------

    @app.get("/models", response_class=HTMLResponse)
    def model_calls_page(
        request: Request,
        ctx: DB,
        run: int | None = None,
        card: str | None = None,
        limit: int = 200,
    ):
        card_id = (
            guard(lambda: refs.resolve_one(ctx.conn, "card", card)) if card else None
        )
        return render(
            request,
            "model_calls.html",
            calls=model_calls(ctx.conn, run, card_id, limit),
            run=run,
            card=card,
            profiles=views.embedding_profiles_view(config),
        )

    @app.get("/models/{call_id}", response_class=HTMLResponse)
    def model_call_page(request: Request, ctx: DB, call_id: int):
        return render(
            request,
            "model_call.html",
            c=guard(lambda: views.model_call_view(ctx.conn, call_id)),
        )

    # --- retrieval evaluation (pooled, blind judging) ------------------------------------

    @app.get("/eval", response_class=HTMLResponse)
    def eval_home(request: Request, ctx: DB):
        run = evaluation.latest_run(ctx.conn)
        return render(
            request,
            "eval.html",
            run=run,
            queries=evaluation.queries(ctx.conn),
            progress=evaluation.progress(ctx.conn, run["id"]) if run else {},
            next_todo=evaluation.next_to_judge(ctx.conn, run["id"]) if run else None,
            metrics=evaluation.metrics(ctx.conn, run["id"]) if run else [],
            coverage=json.loads(run["coverage"] or "{}") if run else {},
            strategies=evaluation.DEFAULT_TEMPLATES,
        )

    @app.post("/eval/run", response_class=HTMLResponse)
    def eval_start(request: Request):
        """A new eval run as a background job; the page reloads when it finishes."""
        profiles = all_profiles()
        templates = list(evaluation.DEFAULT_TEMPLATES)
        job = jobs.submit(
            "eval",
            f"eval|{time.time()}",
            f"eval run: {len(profiles)} models × {', '.join(templates)} + BM25",
            lambda jc: {
                "run_id": evaluation.run(
                    jc.conn, profiles, templates, progress=jc.progress
                )
            },
            {"templates": templates, "profiles": [p.name for p in profiles]},
        )
        return render(
            request,
            "_job_poll.html",
            job=job.view(),
            ahead=jobs.ahead_of(job),
            reload=True,
        )

    @app.get("/eval/{query_id}", response_class=HTMLResponse)
    def eval_query(request: Request, ctx: DB, query_id: int):
        run = evaluation.latest_run(ctx.conn)
        q = next((q for q in evaluation.queries(ctx.conn) if q["id"] == query_id), None)
        if run is None or q is None:
            raise HTTPException(404, "no eval run or unknown query")
        return render(
            request,
            "eval_query.html",
            run=run,
            q=q,
            pool=evaluation.pool(ctx.conn, run["id"], query_id),
            strategies=json.loads(run["strategies"]),
            queries=evaluation.queries(ctx.conn),
            next_todo=evaluation.next_to_judge(ctx.conn, run["id"], after=query_id),
        )

    @app.post("/eval/{query_id}/judge", response_class=HTMLResponse)
    def eval_judge(
        request: Request,
        ctx: DB,
        query_id: int,
        card_id: Annotated[str, Form()],
        grade: Annotated[int, Form()],
    ):
        guard(lambda: evaluation.judge(ctx.conn, query_id, card_id, grade))
        return render(
            request, "_eval_grade.html", query_id=query_id, card_id=card_id, grade=grade
        )

    @app.post("/eval/queries", response_class=HTMLResponse)
    def eval_add_query(ctx: DB, text: Annotated[str, Form()]):
        if text.strip():
            evaluation.add_query(ctx.conn, text)
        return Response(status_code=204, headers={"HX-Refresh": "true"})

    @app.get("/c/{card_id}/models", response_class=HTMLResponse)
    def card_models(request: Request, ctx: DB, card_id: str):
        return render(
            request, "_card_models.html", m=views.card_models_view(ctx.conn, card_id)
        )

    @app.get("/runs", response_class=HTMLResponse)
    def plugin_runs_page(request: Request, ctx: DB, build: int | None = None):
        return render(
            request,
            "plugin_runs.html",
            runs=views.plugin_runs_view(ctx.conn, build),
            build=build,
        )

    @app.get("/runs/{run_id}", response_class=HTMLResponse)
    def plugin_run_page(request: Request, ctx: DB, run_id: int):
        return render(
            request,
            "plugin_run.html",
            r=guard(lambda: views.plugin_run_view(ctx.conn, run_id)),
        )

    # --- local edits -------------------------------------------------------------------

    @app.post("/c/{card_id}/edit", response_class=HTMLResponse)
    def edit_card(
        request: Request,
        ctx: DB,
        card_id: str,
        name: Annotated[str, Form()],
        description: Annotated[str, Form()] = "",
    ):
        current = guard(lambda: ctx.layer.card(card_id))
        changed = {
            k: v
            for k, v in (("name", name.strip()), ("description", description))
            if v != (current[k] or "")
        }
        if changed:
            leased(request, card_id, *changed)
            guard(lambda: ctx.layer.update("card", card_id, **changed))
        return card_update(request, ctx, card_id)

    @app.post("/c/{card_id}/archive", response_class=HTMLResponse)
    def archive_card(request: Request, ctx: DB, card_id: str):
        current = guard(lambda: ctx.layer.card(card_id))
        leased(request, card_id, "position")
        ctx.layer.update("card", card_id, closed=0 if current["closed"] else 1)
        return card_update(request, ctx, card_id, relayout=True)

    @app.post("/c/{card_id}/move-to", response_class=HTMLResponse)
    def move_card_to_list(
        request: Request, ctx: DB, card_id: str, list_id: Annotated[str, Form()]
    ):
        """Panel move: to the bottom of another list."""
        current = guard(lambda: ctx.layer.card(card_id))
        if list_id != current["list_id"]:
            leased(request, card_id, "position")
            last = ctx.conn.execute(
                "SELECT id FROM eff_cards WHERE list_id = ? AND closed = 0 ORDER BY pos DESC LIMIT 1",
                (list_id,),
            ).fetchone()
            guard(
                lambda: ctx.layer.move_card(
                    card_id, list_id, last[0] if last else None, None
                )
            )
        return card_update(request, ctx, card_id, relayout=True)

    @app.post("/c/{card_id}/move")
    def move_card(
        request: Request,
        ctx: DB,
        card_id: str,
        list_id: Annotated[str, Form()],
        prev_id: Annotated[str, Form()] = "",
        next_id: Annotated[str, Form()] = "",
    ):
        leased(request, card_id, "position")
        guard(
            lambda: ctx.layer.move_card(
                card_id, list_id, prev_id or None, next_id or None
            )
        )
        return Response(status_code=204, headers={"HX-Trigger": "localChanged"})

    @app.post("/c/{card_id}/note", response_class=HTMLResponse)
    def add_note(request: Request, ctx: DB, card_id: str, text: Annotated[str, Form()]):
        if text.strip():
            guard(lambda: ctx.layer.add_note(card_id, text))
        return card_update(request, ctx, card_id)

    @app.post("/c/{card_id}/reset", response_class=HTMLResponse)
    def reset_card(request: Request, ctx: DB, card_id: str):
        leased(request, card_id, "name", "description", "position")
        guard(lambda: ctx.layer.reset("card", card_id))
        if card_id.startswith("local-"):  # a reset local card no longer exists
            return HTMLResponse(
                "", headers={"HX-Trigger": "localChanged, boardChanged, closePanel"}
            )
        return card_update(request, ctx, card_id, relayout=True)

    @app.post("/check/{item_id}/toggle", response_class=HTMLResponse)
    def toggle_check(request: Request, ctx: DB, item_id: str):
        guard(lambda: ctx.layer.toggle_check_item(item_id))
        card_id = ctx.conn.execute(
            "SELECT card_id FROM check_items WHERE id = ?", (item_id,)
        ).fetchone()[0]
        return card_update(request, ctx, card_id)

    @app.post("/l/{list_id}/cards", response_class=HTMLResponse)
    def create_card(
        request: Request, ctx: DB, list_id: str, name: Annotated[str, Form()]
    ):
        if not name.strip():
            return Response(status_code=204)
        card_id = guard(lambda: ctx.layer.create_card(list_id, name))
        return render(
            request,
            "_card_tile.html",
            card=views.card_tile(ctx.conn, card_id),
            headers={"HX-Trigger": "localChanged"},
        )

    # --- bulk actions on selected cards (report lists, explorer workbench) ----------------

    BULK_OPS = {"archive", "unarchive", "note", "move"}

    @app.post("/cards/bulk")
    def cards_bulk(
        request: Request,
        ctx: DB,
        op: Annotated[str, Form()],
        cards: Annotated[list[str], Form()],
        list_id: Annotated[str | None, Form()] = None,
        text: Annotated[str | None, Form()] = None,
    ):
        """One step applied to many cards: one op per card (each broadcast live, each
        revertible), lease-checked per card. Cards that can't take the step are
        skipped with the reason; the op ids come back for Undo."""
        if op not in BULK_OPS:
            raise HTTPException(
                400, f"unknown bulk step {op!r}; one of {sorted(BULK_OPS)}"
            )
        if op == "note" and not (text or "").strip():
            raise HTTPException(400, "a note needs text")
        if op == "move" and not list_id:
            raise HTTPException(400, "choose a list to move to")
        target_board = None
        if op == "move":
            row = ctx.conn.execute(
                "SELECT board_id FROM lists WHERE id = ?", (list_id,)
            ).fetchone()
            if row is None:
                raise HTTPException(404, f"no list {list_id!r}")
            target_board = row[0]
        done, skipped = [], []
        for card_id in dict.fromkeys(cards):  # each card once, in the order given
            try:
                current = ctx.layer.card(card_id)
                if op in ("archive", "unarchive", "move"):
                    hub.check([f"card:{card_id}:position"], live_client(request))
                if op == "archive":
                    if current["closed"]:
                        raise LocalError("already archived")
                    op_id = ctx.layer.update("card", card_id, closed=1)
                elif op == "unarchive":
                    if not current["closed"]:
                        raise LocalError("not archived")
                    op_id = ctx.layer.update("card", card_id, closed=0)
                elif op == "note":
                    op_id = ctx.layer.add_note(card_id, text or "")
                else:
                    if current["board_id"] != target_board:
                        raise LocalError("on another board than that list")
                    if current["list_id"] == list_id:
                        raise LocalError("already in that list")
                    last = ctx.conn.execute(
                        "SELECT id FROM eff_cards WHERE list_id = ? AND closed = 0"
                        " ORDER BY pos DESC LIMIT 1",
                        (list_id,),
                    ).fetchone()
                    op_id = ctx.layer.move_card(
                        card_id, list_id, last[0] if last else None, None
                    )
                done.append({"card": card_id, "op": op_id})
            except live.Locked as exc:
                skipped.append({"card": card_id, "reason": str(exc)})
            except (LookupError, LocalError) as exc:
                skipped.append({"card": card_id, "reason": str(exc)})
        log.info("bulk %s: %d done, %d skipped", op, len(done), len(skipped))
        return JSONResponse(
            {
                "op": op,
                "done": done,
                "skipped": skipped,
                "ops": [d["op"] for d in done],
            },
            headers={"HX-Trigger": "localChanged"},
        )

    @app.post("/cards/bulk/undo")
    def cards_bulk_undo(ctx: DB, ops: Annotated[list[int], Form()]):
        """Revert the ops of one bulk step (newest first); already-reverted ones are skipped."""
        reverted, skipped = [], []
        for op_id in sorted(set(ops), reverse=True):
            try:
                ctx.layer.revert(op_id)
                reverted.append(op_id)
            except (LookupError, LocalError) as exc:
                skipped.append({"op": op_id, "reason": str(exc)})
        return JSONResponse(
            {"reverted": reverted, "skipped": skipped},
            headers={"HX-Trigger": "localChanged"},
        )

    @app.get("/cards/lists.json")
    def cards_lists(ctx: DB, cards: Annotated[list[str], Query()]):
        """Where selected cards can be moved: the lists of their board, if they share one."""
        marks = ", ".join("?" for _ in cards)
        boards = {
            r[0]
            for r in ctx.conn.execute(
                f"SELECT DISTINCT board_id FROM eff_cards WHERE id IN ({marks})", cards
            )
        }
        if len(boards) != 1:
            return {
                "board": None,
                "lists": [],
                "reason": f"the selection spans {len(boards)} boards; "
                "moving works within one board",
            }
        board = boards.pop()
        return {
            "board": board,
            "lists": query.rows(
                ctx.conn,
                "SELECT id, name FROM lists WHERE board_id = ?"
                " AND closed = 0 ORDER BY pos",
                (board,),
            ),
        }

    @app.post("/ops/{op_id}/revert", response_class=HTMLResponse)
    def revert_op(request: Request, ctx: DB, op_id: int):
        guard(lambda: ctx.layer.revert(op_id))
        return render(
            request,
            "_audit_local.html",
            **views.audit(ctx.conn, ctx.layer),
            headers={"HX-Trigger": "localChanged"},
        )

    @app.get("/local/badge", response_class=HTMLResponse)
    def local_badge(request: Request, ctx: DB):
        count = ctx.conn.execute("SELECT count(*) FROM local_changes").fetchone()[0]
        return render(request, "_local_badge.html", count=count)

    # --- sync --------------------------------------------------------------------------------

    @app.post("/sync", response_class=HTMLResponse)
    def start_sync(request: Request, full: Annotated[bool, Form()] = False):
        syncer.start(full=full)
        return render(request, "_sync_status.html", sync=syncer.status)

    @app.get("/sync/status", response_class=HTMLResponse)
    def sync_status(request: Request):
        # 286 tells htmx to stop polling once the sync has finished.
        code = 200 if syncer.status.running else 286
        return render(
            request,
            "_sync_status.html",
            sync=syncer.status,
            status_code=code,
            headers=None if syncer.status.running else {"HX-Trigger": "syncFinished"},
        )

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    def location(ctx: Ctx, kind: str, object_id: str) -> str:
        """Where a ref lands: cards open in their board with the panel deep-linked."""
        if kind == "card":
            board_id = ctx.conn.execute(
                "SELECT board_id FROM eff_cards WHERE id = ?", (object_id,)
            ).fetchone()[0]
            return f"/b/{board_id}#card={object_id}"
        return f"/b/{object_id}"

    @app.get("/r/{ref}")
    def resolve_ref(ctx: DB, ref: str):
        """Jump to a board or card by any ref form (shortLink, URL, name, id suffix)."""
        for kind in ("card", "board"):
            try:
                return RedirectResponse(
                    location(ctx, kind, refs.resolve_one(ctx.conn, kind, ref)),
                    status_code=303,
                )
            except LookupError:
                continue
        raise HTTPException(404, f"nothing matches {ref!r}")

    @app.get("/search", response_class=HTMLResponse)
    def search(request: Request, ctx: DB, q: str = ""):
        """Global search: an exact ref jumps straight there; anything else lists matches."""
        found = query.search(ctx.conn, q)
        if (
            found["exact"]
            and not any(found[k] for k in ("attachments", "comments"))
            and len(found["cards"]) <= 1
        ):
            return RedirectResponse(
                location(ctx, found["exact"]["kind"], found["exact"]["id"]),
                status_code=303,
            )
        return render(request, "search.html", s=found, templates_=semantic.STRATEGIES)

    def profiles_by_name() -> dict:
        return embedding_profiles_from(config)[1]

    def all_profiles() -> list:
        return list(embedding_profiles_from(config)[1].values())

    @app.get("/search/semantic", response_class=HTMLResponse)
    def search_semantic(
        request: Request, ctx: DB, q: str, template: str = DEFAULT_TEMPLATE
    ):
        """Semantic results from every embedding profile, side by side (lazy-loaded)."""
        if read_only:
            return render(
                request,
                "_semantic_results.html",
                r=None,
                q=q,
                reason=(
                    "Semantic search is off in read-only mode: every model call is recorded, which needs writes."
                ),
            )
        if template not in semantic.STRATEGIES:
            raise HTTPException(400, f"unknown template {template!r}")
        profiles = all_profiles()
        job = jobs.submit(
            "search",
            f"search|{q}|{template}|{snapshot(ctx.conn)}",
            f"semantic search {q[:60]!r} · {template} · {len(profiles)} models",
            lambda jc: {
                "r": semantic.search(
                    jc.conn, profiles, q, template, progress=jc.progress
                )
            },
            {"q": q, "template": template},
        )
        return job_partial(request, job, "_semantic_results.html", q=q, reason=None)

    # --- cluster explorer ------------------------------------------------------------------

    @app.get("/explore", response_class=HTMLResponse)
    def explore_page(request: Request, ctx: DB):
        boards = query.rows(
            ctx.conn,
            "SELECT id, name FROM boards WHERE deleted = 0 AND closed = 0 ORDER BY name",
        )
        return render(
            request,
            "explore.html",
            profiles=[p.name for p in all_profiles()],
            default=getattr(default_profile(config), "name", None),
            boards=boards,
            templates_=ALL_TEMPLATES,
            cluster_template=subdocs.CLUSTER_TEMPLATE,
        )

    def explore_params(request: Request) -> dict[str, Any]:
        q = request.query_params
        try:
            return {
                "template": q.get("template", subdocs.CLUSTER_TEMPLATE),
                "boards": q.getlist("board") or None,
                "method": q.get("method", "hdbscan"),
                "min_cluster_size": int(q.get("min_cluster_size", 15)),
                # absent: the adopted default (1); present but empty: the library default (= min size)
                "min_samples": (int(q["min_samples"]) if q["min_samples"] else None)
                if "min_samples" in q
                else 1,
                "selection": q.get("selection", "eom"),
                "epsilon": float(q.get("epsilon") or 0),
                "dims": int(q.get("dims", 16)),
                "reducer": q.get("reducer", "umap"),
                "k": int(q.get("k", 8)),
            }
        except ValueError as exc:
            raise HTTPException(400, f"bad clustering parameter: {exc}") from exc

    def map_key(
        conn: sqlite3.Connection,
        profile: str,
        projection: str,
        points: str,
        params: dict[str, Any],
    ) -> str:
        """The job key of one explorer map: what it was computed from, exactly."""
        return f"explore|{profile}|{projection}|{points}|{sorted(params.items())}|{snapshot(conn)}"

    @app.post("/explore/board")
    def explore_board(
        request: Request,
        ctx: DB,
        mode: Annotated[str, Form()],
        name: Annotated[str, Form()],
        profile: str,
        projection: str = "pca",
        points: str = "cards",
    ):
        """Turn the explorer's current view into a synthetic board and open it.
        live: a board defined by these parameters (re-clusters as cards change);
        snapshot: the current readout frozen (each card pinned to its cluster)."""
        name = name.strip()
        if not name:
            raise HTTPException(400, "give the board a name")
        if profile not in profiles_by_name():
            raise HTTPException(404, f"no embedding profile {profile!r}")
        params = explore_params(request)
        cluster = {k: v for k, v in params.items() if k not in ("template", "boards")}
        result, job_id = None, None
        if mode == "snapshot":
            job = jobs.find(map_key(ctx.conn, profile, projection, points, params))
            if job is None or job.status != "done" or job.result is None:
                raise HTTPException(
                    409,
                    "the map for these settings is not loaded (or no longer in memory); "
                    "load it, then save the snapshot",
                )
            result, job_id = job.result, job.id
        try:
            text = explore.board_definition(
                mode,
                profile,
                params["template"],
                params["boards"],
                cluster,
                result,
                utcnow_minus(0),
                job_id,
                f"/explore?{request.url.query}",
            )
            plugin_synthetic.define(ctx.conn, name, text)
        except (ValueError, PluginError) as exc:
            raise HTTPException(400, str(exc)) from exc
        log.info("explorer saved a %s board %r (%s)", mode, name, profile)
        submit_build(ctx.conn, name, force=True)
        return JSONResponse(
            {"redirect": f"/s/{quote(name)}", "name": name, "mode": mode}
        )

    @app.get("/explore/data.json")
    def explore_data(
        request: Request,
        ctx: DB,
        profile: str,
        projection: str = "pca",
        points: str = "cards",
    ):
        chosen = embedding_profiles_from(config)[1].get(profile)
        if chosen is None:
            raise HTTPException(404, f"no embedding profile {profile!r}")
        params = explore_params(request)
        cluster = {k: v for k, v in params.items() if k not in ("template", "boards")}
        scope = f" · {len(params['boards'])} board(s)" if params["boards"] else ""
        described = f"{params['template']} · {explore.describe(explore.settings(**cluster))}{scope}"
        job = jobs.submit(
            "explore",
            map_key(ctx.conn, profile, projection, points, params),
            f"cluster map ({'sub-documents' if points == 'subdocs' else 'cards'}): {profile} · {described} · map {projection.upper()}",
            lambda jc: explore.explore(
                jc.conn,
                chosen,
                projection=projection,
                points=points,
                can_embed=not read_only,
                progress=jc.progress,
                **params,
            ),
            {"profile": profile, "projection": projection, "points": points, **params},
        )
        return job_json(job)

    @app.get("/explore/compare.json")
    def explore_compare(request: Request, ctx: DB):
        params = explore_params(request)
        profiles = all_profiles()
        job = jobs.submit(
            "compare",
            f"compare|{sorted(params.items())}|{snapshot(ctx.conn)}",
            f"compare models: {', '.join(p.name for p in profiles)} · {params['template']} · "
            f"{explore.describe(explore.settings(**{k: v for k, v in params.items() if k not in ('template', 'boards')}))}",
            lambda jc: explore.compare(
                jc.conn,
                profiles,
                can_embed=not read_only,
                progress=jc.progress,
                **params,
            ),
            params,
        )
        return job_json(job)

    @app.post("/explore/sweep")
    def explore_sweep_run(
        request: Request,
        profile: str = Form(...),
        template: str = Form(subdocs.CLUSTER_TEMPLATE),
    ):
        """Run `cluster sweep` for one profile as a job (recorded in cluster_sweeps)."""
        chosen = embedding_profiles_from(config)[1].get(profile)
        if chosen is None:
            raise HTTPException(404, f"no embedding profile {profile!r}")

        def run(jc):
            started = time.perf_counter()
            result = sweep.sweep(jc.conn, chosen, template, None, progress=jc.progress)
            return {
                "sweep_id": sweep.record(
                    jc.conn,
                    result,
                    None,
                    sweep.SUBSAMPLES,
                    time.perf_counter() - started,
                )
            }

        job = jobs.submit(
            "sweep",
            f"sweep|{profile}|{template}|{time.time()}",
            f"clustering sweep: {profile} · {template} ({len(sweep.settings())} settings)",
            run,
            {"profile": profile, "template": template},
        )
        return JSONResponse(
            {"job": job.view(), "ahead": jobs.ahead_of(job)}, status_code=202
        )

    @app.get("/explore/sweeps.json")
    def explore_sweeps(ctx: DB, template: str | None = None):
        """Recorded parameter sweeps (`cluster sweep`), newest per profile × template × scope."""
        return JSONResponse(sweep.latest(ctx.conn, template))

    similar_cache: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
    similar_lock = threading.Lock()

    def card_text_hash(conn: sqlite3.Connection, card_id: str) -> str:
        row = conn.execute(
            "SELECT name, description FROM eff_cards WHERE id = ?", (card_id,)
        ).fetchone()
        return hashlib.sha1(
            json.dumps(tuple(row) if row else None).encode()
        ).hexdigest()

    @app.get("/c/{card_id}/similar", response_class=HTMLResponse)
    def card_similar(
        request: Request,
        ctx: DB,
        card_id: str,
        template: str = DEFAULT_TEMPLATE,
        refresh: bool = False,
    ):
        """Similar cards, remembered per card: opening a panel shows the last result
        at once (with its age) unless the card's own text changed or it is older
        than SIMILAR_TTL_S. Only then (or on Refresh) are the models asked again,
        so opening panels never floods the model lane."""
        if read_only:
            return render(
                request,
                "_semantic_results.html",
                r=None,
                q=None,
                reason=(
                    "Similar cards are off in read-only mode: every model call is recorded, which needs writes."
                ),
            )
        key, text = (card_id, template), card_text_hash(ctx.conn, card_id)
        with similar_lock:
            cached = similar_cache.get(key)
        fresh = (
            cached is not None
            and cached["text"] == text
            and time.time() - cached["at"] < SIMILAR_TTL_S
        )
        if fresh and not refresh:
            return render(
                request,
                "_semantic_results.html",
                r=cached["r"],
                q=None,
                reason=None,
                compact=True,
                cached_at=datetime.fromtimestamp(cached["at"], UTC).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
                card_id=card_id,
            )
        profiles = all_profiles()

        def work(jc):
            r = semantic.similar_to(
                jc.conn, profiles, card_id, template, progress=jc.progress
            )
            with similar_lock:
                similar_cache[key] = {"r": r, "text": text, "at": time.time()}
                similar_cache.move_to_end(key)
                while len(similar_cache) > SIMILAR_KEPT:
                    similar_cache.popitem(last=False)
            return {"r": r}

        job = jobs.submit(
            "similar",
            f"similar|{card_id}|{template}|{text}|{time.time() if refresh else ''}",
            f"similar cards to {card_id[-8:]} · {template} · {len(profiles)} models",
            work,
            {"card": card_id, "template": template},
        )
        if (
            job.status == "done"
        ):  # a job that ran before the cache was filled (or was evicted)
            return render(
                request,
                "_semantic_results.html",
                **job.result,
                q=None,
                reason=None,
                compact=True,
                cached_at=utcnow_minus(0),
                card_id=card_id,
            )
        return render(
            request,
            "_job_wait.html",
            job=job.view(),
            ahead=jobs.ahead_of(job),
            url=str(request.url.remove_query_params("refresh")),
        )

    return app
