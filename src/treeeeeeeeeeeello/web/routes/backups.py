"""Backups: the list with the schedule, making, verifying and pruning, how to restore."""

from __future__ import annotations

import shlex
import time
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse

from ... import backups, schedule
from ...store import utcnow
from ..deps import Web, guard


def register(app: FastAPI, web: Web) -> None:
    checked: dict[str, str] = {}  # verified by this server: when, by backup name

    def run(request: Request, title: str, work: Callable[..., Any]) -> HTMLResponse:
        """One job; the page reloads when it is done, or shows why it failed."""
        job = web.jobs.submit("ops", f"backups|{title}|{time.time()}", title, work)
        return web.render(
            request,
            "_job_poll.html",
            job=job.view(),
            ahead=web.jobs.ahead_of(job),
            reload=True,
        )

    @app.get("/backups", response_class=HTMLResponse)
    def backups_page(request: Request):
        """Every backup, and what the schedule ran last and runs next."""
        found = backups.list_backups(web.config)
        keep = web.config.schedule.backup_keep
        return web.render(
            request,
            "backups.html",
            backups=found,
            old=backups.beyond(found, keep) if keep else [],
            checked=checked,
            folder=backups.folder(web.config),
            schedule=schedule.status(web.config),
            syncing=web.syncer.status.running,
        )

    @app.post("/backups", response_class=HTMLResponse)
    def backup_create(request: Request):
        """Make a backup now, as a job."""

        def work(jc):
            return backups.create(web.config, progress=jc.progress).view()

        return run(request, "back up the store and attachments", work)

    @app.post("/backups/prune", response_class=HTMLResponse)
    def backups_prune(request: Request, names: Annotated[list[str], Form()]):
        """Delete old scheduled backups: only those the user was shown."""
        keep = web.config.schedule.backup_keep
        if keep is None:
            raise HTTPException(400, "[schedule] backup_keep is not set")

        def work(jc):
            only = set(names)
            return {"deleted": backups.prune(web.config, keep, only, jc.progress)}

        return run(request, "delete old scheduled backups", work)

    @app.post("/backups/{name}/verify", response_class=HTMLResponse)
    def backup_verify(request: Request, name: str):
        """Check one backup against its manifest, as a job."""
        backup = guard(lambda: backups.find(web.config, name))

        def work(jc):
            result = backups.verify(backup, jc.progress)
            if not result["ok"]:
                checked.pop(name, None)
                raise backups.BackupError("; ".join(result["problems"]))
            checked[name] = utcnow()
            return result

        return run(request, f"verify backup {name}", work)

    @app.get("/backups/{name}/restore", response_class=HTMLResponse)
    def backup_restore(request: Request, name: str):
        """Only the commands: a server cannot replace the store it holds open."""
        backup = guard(lambda: backups.find(web.config, name))
        args = ["treeeeeeeeeeeello"]
        if web.config.path is not None:
            args += ["--config", str(web.config.path.resolve())]
        args += ["--data-dir", str(web.config.data_dir.resolve())]
        stop = [
            f"treeeeeeeeeeeello procs stop {shlex.quote(p.name)}"
            for p in backups.servers(web.config)
        ]
        restore = shlex.join([*args, "backups", "restore", name])
        return web.render(
            request, "backup_restore.html", b=backup, commands=[*stop, restore]
        )
