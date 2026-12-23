"""Operator view: /ops and /metrics, processes, thread stacks, health."""

from __future__ import annotations

import os
import sqlite3
import time
import traceback
from collections import Counter
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response

from ... import model_tools, operations, procs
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
        """What the server is doing now, and the operator actions."""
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
        """Run one operator action as a job (the same ones as `ops run`)."""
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
        """The last health checks run from the web."""
        return web.render(
            request, "_ops_doctor.html", doctor=getattr(app.state, "last_doctor", None)
        )

    @app.get("/ops.json")
    def ops_json(ctx: DB):
        """The figures of /ops as JSON."""
        return ops_view(ctx.conn)

    @app.get("/metrics")
    def prometheus_metrics(ctx: DB):
        """The figures of /ops for Prometheus."""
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

    # --- processes: the table, stopping, logs ------------------------------------------

    def our_ports(request: Request) -> list[int]:
        return model_tools.known_ports(web.config, request.url.port or 8421)

    @app.get("/procs", response_class=HTMLResponse)
    def procs_fragment(request: Request, job: int | None = None):
        """The table; with ?job= also the progress or error of that stop request."""
        rows, strays = procs.summary(our_ports(request))
        owners: dict[str, list[str]] = {}
        for row in rows:
            row["self"] = row["pid"] == os.getpid()
            if not row["self"]:
                owners.setdefault(row["owner"], []).append(row["name"])
        stopping = web.jobs.get(job) if job is not None else None
        return web.render(
            request,
            "_procs_table.html",
            procs=rows,
            orphans=strays,
            owners=owners,
            registry=procs.registry_dir(),
            job=stopping.view() if stopping else None,
            ahead=web.jobs.ahead_of(stopping) if stopping else 0,
        )

    def stop_job(
        request: Request, title: str, stop: Callable[[], list[str]]
    ) -> HTMLResponse:
        """Stopping can take seconds per process, so it is a job; the table shows it."""

        def work(jc) -> None:
            jc.progress(title)
            stopped = stop()
            jc.progress(f"stopped: {', '.join(stopped) or 'nothing was running'}")

        log.info("%s, from the web UI", title)
        job = web.jobs.submit("ops", f"procs|{title}", title, work)
        return procs_fragment(request, job.id)

    @app.post("/procs/{name}/stop", response_class=HTMLResponse)
    def procs_stop(request: Request, name: str):
        """Stop one process this project started."""
        proc = procs.get(name)
        if proc is not None and proc.pid == os.getpid():
            raise HTTPException(
                400,
                "this is the server you are using; stop it from its terminal or "
                f"`treeeeeeeeeeeello procs stop {name}`",
            )
        return stop_job(
            request, f"stop {name}", lambda: [name] if procs.stop(name) else []
        )

    @app.post("/procs/stop", response_class=HTMLResponse)
    def procs_stop_many(
        request: Request,
        owner: str | None = None,
        owner_gone: bool = False,
        orphans: bool = False,
    ):
        """Stop everything one owner started, everything whose owner is gone, or the
        orphans. Never this server itself."""
        ports = our_ports(request)

        def stop_chosen() -> list[str]:
            return procs.stop_many(
                p
                for p in procs.choose(owner=owner, gone=owner_gone)
                if p.pid != os.getpid()
            )

        if orphans:
            return stop_job(
                request,
                "stop orphans",
                lambda: [f"pid {pid}" for _, pid, _ in procs.stop_orphans(ports)],
            )
        if owner or owner_gone:
            what = f"started by {owner}" if owner else "whose owner is gone"
            return stop_job(request, f"stop everything {what}", stop_chosen)
        raise HTTPException(400, "say what to stop: owner, owner_gone or orphans")

    @app.get("/procs/{name}/logs", response_class=HTMLResponse)
    def procs_logs(
        request: Request, name: str, lines: Annotated[int, Query(ge=1, le=2000)] = 200
    ):
        """The end of a registered process's log. The file is the one its registry
        record names; nothing in the request can point elsewhere."""
        proc = procs.get(name)
        if proc is None or proc.name != name:
            raise HTTPException(404, f"no registered process {name!r} is running")
        return web.render(
            request, "_procs_log.html", proc=proc, text=proc.log_tail(lines)
        )

    @app.get("/healthz")
    def healthz():
        """Answers 200 while the server is up."""
        return {"ok": True}
