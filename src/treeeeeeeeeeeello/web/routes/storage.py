"""/storage: what takes up disk space, measured as a job, and compacting it."""

from __future__ import annotations

import time

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse

from ... import storage
from ..deps import Web


def register(app: FastAPI, web: Web) -> None:
    @app.get("/storage", response_class=HTMLResponse)
    def storage_page(request: Request):
        """Each visit measures anew: `at` tells its polls from another visit's."""
        return web.render(request, "storage.html", at=int(time.time()))

    @app.get("/storage/size", response_class=HTMLResponse)
    def storage_size(request: Request, at: int = 0):
        """The size of every table, index and folder, measured as a job."""
        job = web.jobs.submit(
            "ops",
            f"storage|{at}",
            "measure the store",
            lambda jc: {"size": storage.size(web.config, jc.progress)},
        )
        return web.job_partial(request, job, "_storage_size.html")
