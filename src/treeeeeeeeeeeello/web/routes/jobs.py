"""Background jobs: the list, one job's page and progress, the top-bar badge, cancel."""

from __future__ import annotations

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from ..deps import Web, is_htmx, utcnow_minus


def register(app: FastAPI, web: Web) -> None:
    @app.get("/jobs", response_class=HTMLResponse)
    def jobs_page(request: Request):
        """Every recent job, and the processes this project started."""
        page = "_jobs_table.html" if is_htmx(request) else "jobs.html"
        return web.render(
            request,
            page,
            jobs=[j.view() for j in web.jobs.recent()],
            sync=web.syncer.status,
        )

    @app.get("/jobs/badge", response_class=HTMLResponse)
    def jobs_badge(request: Request):
        """Running and failed jobs, for the top bar."""
        active = web.jobs.active()
        running = next((j for j in active if j.status == "running"), None)
        failed = [
            j
            for j in web.jobs.recent(20)
            if j.status == "failed"
            and j.finished_at
            and j.finished_at >= utcnow_minus(600)
        ]
        return web.render(
            request,
            "_jobs_badge.html",
            running=running.view() if running else None,
            queued=sum(1 for j in active if j.status == "queued"),
            failed=len(failed),
            sync_running=web.syncer.status.running,
        )

    @app.get("/jobs/list.json")
    def jobs_list():
        """Every remembered job, newest first (`jobs list` and `jobs watch` read this)."""
        return JSONResponse([j.view() for j in web.jobs.recent()])

    @app.get("/jobs/{job_id}.json")
    def job_status(job_id: int):
        """One job's state, and its result once done."""
        job = web.jobs.get(job_id)
        if job is None:
            raise HTTPException(
                404, f"no job #{job_id} (the server keeps the most recent jobs only)"
            )
        return JSONResponse({**job.view(steps=True), "ahead": web.jobs.ahead_of(job)})

    @app.post("/jobs/{job_id}/cancel")
    def job_cancel(
        request: Request, job_id: int, why: str = "cancelled from the web UI"
    ):
        """Cancel a job: at once if queued, at its next step if running."""
        job = web.jobs.cancel(job_id, why)
        if job is None:
            raise HTTPException(404, f"no job #{job_id}")
        if is_htmx(request):
            return Response(status_code=204, headers={"HX-Trigger": "jobsChanged"})
        return JSONResponse(job.view())

    @app.get("/jobs/{job_id}/progress", response_class=HTMLResponse)
    def job_progress(request: Request, job_id: int, reload: bool = False):
        """Self-refreshing progress fragment; with ?reload=1 the page reloads when the job is done."""
        job = web.jobs.get(job_id)
        if job is None:
            raise HTTPException(
                404, f"no job #{job_id} (the server keeps the most recent jobs only)"
            )
        headers = {"HX-Refresh": "true"} if reload and job.status == "done" else None
        return web.render(
            request,
            "_job_poll.html",
            job=job.view(),
            ahead=web.jobs.ahead_of(job),
            reload=reload,
            headers=headers,
        )

    @app.get("/jobs/{job_id}", response_class=HTMLResponse)
    def job_page(request: Request, job_id: int):
        """One job with every step, its timing, and the traceback if it failed."""
        job = web.jobs.get(job_id)
        if job is None:
            raise HTTPException(
                404, f"no job #{job_id} (the server keeps the most recent jobs only)"
            )
        page = "_job_detail.html" if is_htmx(request) else "job.html"
        return web.render(
            request, page, job=job.view(steps=True), ahead=web.jobs.ahead_of(job)
        )
