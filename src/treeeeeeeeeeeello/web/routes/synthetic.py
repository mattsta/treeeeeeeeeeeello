"""Synthetic workspaces: derived, read-only placements, their editor, pins and curation."""

from __future__ import annotations

from typing import Annotated
from urllib.parse import quote, unquote

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from ...plugins import cards as plugin_cards
from ...plugins import curation
from ...plugins import runner as plugin_runner
from ...plugins import synthetic as plugin_synthetic
from ...plugins.base import PluginError
from ...plugins.pins import PinError
from .. import views
from ..deps import DB, Web, live_client, log


def register(app: FastAPI, web: Web) -> None:
    def synthetic_editor(
        request: Request,
        name: str,
        text: str,
        error: str | None = None,
        is_new: bool = False,
        status_code: int = 200,
    ) -> HTMLResponse:
        return web.render(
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
        if verdict.get("stale") and not web.read_only:
            job = web.submit_build(ctx.conn, name)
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
        return web.render(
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

    @app.post("/s/{name}/build")
    def synthetic_rebuild(ctx: DB, name: str):
        web.submit_build(ctx.conn, name, force=True)
        return Response(status_code=204, headers={"HX-Redirect": f"/s/{quote(name)}"})

    # --- curating snapshot boards ---------------------------------------------------------

    def announce_board_change(request: Request, name: str, what: str) -> None:
        """Tell everyone viewing a synthetic board that its topics changed, and by whom."""
        who = unquote(request.headers.get("x-live-name", "")).strip() or "someone"
        web.hub.notify_room(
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
        return web.render(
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
        return web.render(request, "synthetic_compare.html", c=result, name=name)

    @app.post("/s/{name}/compare/embed", response_class=HTMLResponse)
    def synthetic_compare_embed(request: Request, ctx: DB, name: str):
        """Compute the missing vectors of cards new since the snapshot (a visible job)."""
        result = curation.compare(ctx.conn, name)
        profile = web.profiles_by_name().get(result["profile"])
        if profile is None:
            raise HTTPException(404, f"no embedding profile {result['profile']!r}")
        missing = result["without_vector"]
        template = result["template"]

        def work(jc):
            cards = plugin_cards.load_by_ids(jc.conn, missing)
            from ...plugins.vectors import Embedder

            ids = Embedder(
                profile, jc.conn, label=f"compare {name}", progress=jc.progress
            ).embed_cards(cards, template, "clustering", skip_over_length=True)
            return {"embedded": len(ids)}

        job = web.jobs.submit(
            "embed",
            f"compare-embed|{name}|{len(missing)}|{web.snapshot(ctx.conn)}",
            f"vectors for {len(missing)} new cards on {name!r} ({profile.name} {template})",
            work,
            {"board": name, "cards": len(missing)},
        )
        return web.render(
            request,
            "_job_poll.html",
            job=job.view(),
            ahead=web.jobs.ahead_of(job),
            reload=True,
        )
