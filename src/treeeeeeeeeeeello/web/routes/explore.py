"""Cluster explorer: maps, model comparison, sweeps, saving a view as a board."""

from __future__ import annotations

import sqlite3
import time
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from ... import query
from ...embedding.profiles import default_profile
from ...embedding.profiles import from_config as embedding_profiles_from
from ...plugins import explore, subdocs, sweep
from ...plugins import synthetic as plugin_synthetic
from ...plugins.base import PluginError
from ...plugins.vectors import ALL_TEMPLATES
from ..deps import DB, Web, log, utcnow_minus


def register(app: FastAPI, web: Web) -> None:
    @app.get("/explore", response_class=HTMLResponse)
    def explore_page(request: Request, ctx: DB):
        boards = query.rows(
            ctx.conn,
            "SELECT id, name FROM boards WHERE deleted = 0 AND closed = 0 ORDER BY name",
        )
        return web.render(
            request,
            "explore.html",
            profiles=[p.name for p in web.all_profiles()],
            default=getattr(default_profile(web.config), "name", None),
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
        return f"explore|{profile}|{projection}|{points}|{sorted(params.items())}|{web.snapshot(conn)}"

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
        if profile not in web.profiles_by_name():
            raise HTTPException(404, f"no embedding profile {profile!r}")
        params = explore_params(request)
        cluster = {k: v for k, v in params.items() if k not in ("template", "boards")}
        result, job_id = None, None
        if mode == "snapshot":
            job = web.jobs.find(map_key(ctx.conn, profile, projection, points, params))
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
        web.submit_build(ctx.conn, name, force=True)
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
        chosen = embedding_profiles_from(web.config)[1].get(profile)
        if chosen is None:
            raise HTTPException(404, f"no embedding profile {profile!r}")
        params = explore_params(request)
        cluster = {k: v for k, v in params.items() if k not in ("template", "boards")}
        scope = f" · {len(params['boards'])} board(s)" if params["boards"] else ""
        described = f"{params['template']} · {explore.describe(explore.settings(**cluster))}{scope}"
        job = web.jobs.submit(
            "explore",
            map_key(ctx.conn, profile, projection, points, params),
            f"cluster map ({'sub-documents' if points == 'subdocs' else 'cards'}): {profile} · {described} · map {projection.upper()}",
            lambda jc: explore.explore(
                jc.conn,
                chosen,
                projection=projection,
                points=points,
                can_embed=not web.read_only,
                progress=jc.progress,
                **params,
            ),
            {"profile": profile, "projection": projection, "points": points, **params},
        )
        return web.job_json(job)

    @app.get("/explore/compare.json")
    def explore_compare(request: Request, ctx: DB):
        params = explore_params(request)
        profiles = web.all_profiles()
        job = web.jobs.submit(
            "compare",
            f"compare|{sorted(params.items())}|{web.snapshot(ctx.conn)}",
            f"compare models: {', '.join(p.name for p in profiles)} · {params['template']} · "
            f"{explore.describe(explore.settings(**{k: v for k, v in params.items() if k not in ('template', 'boards')}))}",
            lambda jc: explore.compare(
                jc.conn,
                profiles,
                can_embed=not web.read_only,
                progress=jc.progress,
                **params,
            ),
            params,
        )
        return web.job_json(job)

    @app.post("/explore/sweep")
    def explore_sweep_run(
        request: Request,
        profile: str = Form(...),
        template: str = Form(subdocs.CLUSTER_TEMPLATE),
    ):
        """Run `cluster sweep` for one profile as a job (recorded in cluster_sweeps)."""
        chosen = embedding_profiles_from(web.config)[1].get(profile)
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

        job = web.jobs.submit(
            "sweep",
            f"sweep|{profile}|{template}|{time.time()}",
            f"clustering sweep: {profile} · {template} ({len(sweep.settings())} settings)",
            run,
            {"profile": profile, "template": template},
        )
        return JSONResponse(
            {"job": job.view(), "ahead": web.jobs.ahead_of(job)}, status_code=202
        )

    @app.get("/explore/sweeps.json")
    def explore_sweeps(ctx: DB, template: str | None = None):
        """Recorded parameter sweeps (`cluster sweep`), newest per profile × template × scope."""
        return JSONResponse(sweep.latest(ctx.conn, template))
