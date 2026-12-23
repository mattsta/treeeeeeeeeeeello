"""Plugins: what is available, and running one over a scope of cards as a job."""

from __future__ import annotations

import time
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from ... import chat, query, refs
from ...embedding.profiles import default_profile
from ...plugins import runner, scoped
from ...plugins.base import PluginError
from ..deps import DB, Web, guard, log

PARAM = "param:"  # form fields carrying plugin parameters start with this
LANE_KIND = {"chat model": "categorize", "embedding model": "embed", None: "plugin"}


async def form_fields(request: Request) -> list[tuple[str, Any]]:
    """Every field of the form, whatever its name (each plugin has its own)."""
    return (await request.form()).multi_items()


def register(app: FastAPI, web: Web) -> None:
    @app.get("/plugins", response_class=HTMLResponse)
    def plugins_page(request: Request, ctx: DB):
        """Every plugin with its parameters, and a form to run it."""
        return web.render(
            request,
            "plugins.html",
            plugins=scoped.described(),
            statuses=scoped.STATUSES,
            boards=query.rows(
                ctx.conn,
                "SELECT id, name FROM boards WHERE deleted = 0 AND closed = 0 ORDER BY name",
            ),
        )

    @app.post("/plugins/{name}/run", response_class=HTMLResponse)
    def plugin_start(
        request: Request,
        ctx: DB,
        name: str,
        form: Annotated[list[tuple[str, Any]], Depends(form_fields)],
    ):
        """Run a plugin as a job, then open the recorded run. Mistakes in the
        parameters are answered here, before anything is queued."""
        status = next((v for k, v in form if k == "status"), "open")
        if status not in scoped.STATUSES:
            raise HTTPException(400, f"status must be one of {scoped.STATUSES}")
        try:
            plugin = runner.get(name)
        except PluginError as exc:
            raise HTTPException(404, str(exc)) from exc
        try:
            params = scoped.parse_params(
                plugin,
                {k[len(PARAM) :]: str(v) for k, v in form if k.startswith(PARAM)},
            )
        except PluginError as exc:
            raise HTTPException(400, str(exc)) from exc
        boards = guard(
            lambda: [
                refs.resolve_one(ctx.conn, "board", str(v))
                for k, v in form
                if k == "board" and v
            ]
        )
        scope = f"{len(boards)} board(s)" if boards else "every board"

        def work(jc):
            run_id, cards = scoped.run(
                jc.conn,
                name,
                params,
                boards or None,
                status,
                default_profile(web.config),
                chat.from_config(web.config, web.env_file),
                jc.progress,
            )
            return {"run_id": run_id, "cards": cards}

        job = web.jobs.submit(
            LANE_KIND[scoped.needs(plugin)],
            f"plugin|{name}|{time.time()}",
            f"plugin {name} over {scope}, {status} cards",
            work,
            {"plugin": name, "params": params, "boards": boards, "status": status},
        )
        log.info("plugin %s requested over %s (%s)", name, scope, status)
        return plugin_job(request, job.id)

    @app.get("/plugins/jobs/{job_id}", response_class=HTMLResponse)
    def plugin_job(request: Request, job_id: int):
        """Progress of a run started here; opens the run's page when it is done."""
        job = web.jobs.get(job_id)
        if job is None:
            raise HTTPException(
                404, f"no job #{job_id} (the server keeps the most recent jobs only)"
            )
        if job.status == "done" and job.result:
            return Response(
                status_code=200,
                headers={"HX-Redirect": f"/runs/{job.result['run_id']}"},
            )
        return web.render(
            request,
            "_job_wait.html" if job.status != "cancelled" else "_job_progress.html",
            job=job.view(),
            ahead=web.jobs.ahead_of(job),
            url=f"/plugins/jobs/{job.id}",
        )
