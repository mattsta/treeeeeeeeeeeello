"""Operator view: /ops and /metrics, processes, thread stacks, health."""

from __future__ import annotations

import os
import sqlite3
import time
import traceback
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from ... import operations, procs
from ...embedding.profiles import from_config as embedding_profiles_from
from ...jobs import Job
from ..deps import DB, Web, is_htmx, log, utcnow_minus
from ..metrics import prometheus


def register(app: FastAPI, web: Web) -> None:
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

    # --- operator view: /ops and /metrics ---------------------------------------------

    def db_stats(conn: sqlite3.Connection) -> dict[str, Any]:
        path = web.config.db_path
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
        recent = web.jobs.recent(200)
        by_status = Counter(j.status for j in recent)
        running = next((j for j in recent if j.status == "running"), None)
        return {
            "queued": by_status.get("queued", 0),
            "running": by_status.get("running", 0),
            "failed_recent": by_status.get("failed", 0),
            "done_recent": by_status.get("done", 0),
            "running_title": running.title if running else None,
            **{f"queued_{lane}": v["queued"] for lane, v in web.jobs.lanes().items()},
            "lanes": web.jobs.lanes(),
            "running_for_s": round(
                time.time() - datetime.fromisoformat(running.started_at).timestamp()
            )
            if running and running.started_at
            else None,
        }

    def ops_view(conn: sqlite3.Connection) -> dict[str, Any]:
        return {
            "requests": web.metrics.view(),
            "live": web.hub.metrics(),
            "db": db_stats(conn),
            "jobs": jobs_stats(),
            "read_only": web.read_only,
            "pid": os.getpid(),
            "threads": int(web.config.server_setting("threads")),
        }

    @app.get("/ops", response_class=HTMLResponse)
    def ops_page(request: Request, ctx: DB):
        page = "_ops_panel.html" if is_htmx(request) else "ops.html"
        return web.render(
            request,
            page,
            ops=ops_view(ctx.conn),
            groups=action_groups(),
        )

    def action_groups() -> dict[str, list[operations.Operation]]:
        """The page's buttons: every registered operation, by group."""
        ctx = operations.OperationContext(web.config, web.env_file)
        groups: dict[str, list[operations.Operation]] = {}
        for operation in operations.operations(ctx).values():
            groups.setdefault(operation.group, []).append(operation)
        return groups

    def ops_action_job(action: str) -> Job:
        """The work behind one /ops button, as a visible, logged job."""
        ctx = operations.OperationContext(web.config, web.env_file)
        try:
            operation = operations.get(ctx, action)
        except LookupError:
            raise HTTPException(404, f"no ops action {action!r}") from None

        def work(jc):
            result = operation.run(ctx, jc.progress)
            if action == "doctor":  # the page shows the last checks (/ops/doctor)
                app.state.last_doctor = {"at": utcnow_minus(0), **result}
                return {"status": result["status"]}
            return result

        # Every click is a new job, except backups to the same destination.
        unique = operation.params.get("dest") or time.time()
        return web.jobs.submit(
            "ops",
            f"ops|{action}|{unique}",
            operation.title,
            work,
            dict(operation.params),
        )

    @app.post("/ops/{action}", response_class=HTMLResponse)
    def ops_action(request: Request, action: str):
        job = ops_action_job(action)
        log.info("ops action %s started from the web UI (job #%d)", action, job.id)
        return web.render(
            request,
            "_job_poll.html",
            job=job.view(),
            ahead=web.jobs.ahead_of(job),
            reload=False,
        )

    @app.get("/ops/doctor", response_class=HTMLResponse)
    def ops_doctor(request: Request):
        return web.render(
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

    @app.get("/procs", response_class=HTMLResponse)
    def procs_fragment(request: Request):
        ports = [
            request.url.port or 8421,
            *(p.port for p in embedding_profiles_from(web.config)[1].values()),
        ]
        rows, strays = procs.summary(ports)
        return web.render(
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

    @app.get("/healthz")
    def healthz():
        return {"ok": True}
