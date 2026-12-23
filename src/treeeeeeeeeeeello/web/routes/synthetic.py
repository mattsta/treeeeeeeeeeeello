"""Synthetic workspaces: derived, read-only placements, their editor, pins and curation."""

from __future__ import annotations

from typing import Annotated, Any
from urllib.parse import quote, unquote

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from ...plugins import curation
from ...plugins import runner as plugin_runner
from ...plugins import synthetic as plugin_synthetic
from ...plugins.base import PluginError
from ...plugins.pins import PinError
from .. import views
from ..deps import DB, Ctx, Web, guard, live_client, log


def register(app: FastAPI, web: Web) -> None:
    def synthetic_editor(
        request: Request,
        name: str,
        text: str,
        error: str | None = None,
        base: int | None = None,
        status_code: int = 200,
    ) -> HTMLResponse:
        """`base`: the version being edited (None: a new board)."""
        return web.render(
            request,
            "synthetic_edit.html",
            name=name,
            text=text,
            error=error,
            base=base,
            is_new=base is None,
            plugins=list(plugin_runner.registry().values()),
            status_code=status_code,
        )

    def current(ctx: Ctx, name: str) -> dict[str, Any]:
        return guard(lambda: plugin_synthetic.latest(ctx.conn, name))

    @app.get("/synthetic", response_class=HTMLResponse)
    def synthetic_all(request: Request, ctx: DB):
        """Every synthetic board, the retired ones apart."""
        return web.render(
            request,
            "synthetic_list.html",
            boards=plugin_synthetic.definitions(ctx.conn),
            retired=plugin_synthetic.definitions(ctx.conn, retired=True),
        )

    @app.get("/synthetic/new", response_class=HTMLResponse)
    def synthetic_new(request: Request):
        """Write a new synthetic board."""
        return synthetic_editor(request, "", plugin_synthetic.EXAMPLE)

    @app.get("/s/{name}/edit", response_class=HTMLResponse)
    def synthetic_edit(request: Request, ctx: DB, name: str):
        """Edit a synthetic board's definition."""
        found = current(ctx, name)
        return synthetic_editor(request, name, found["toml"], base=found["id"])

    @app.post("/synthetic", response_class=HTMLResponse)
    def synthetic_save(
        request: Request,
        ctx: DB,
        name: Annotated[str, Form()],
        text: Annotated[str, Form()],
        base: Annotated[str, Form()] = "",
    ):
        """Validate and store a definition; errors re-render the editor inline."""
        name, text = name.strip(), text.replace("\r\n", "\n")
        version = int(base) if base.isdecimal() else None
        if not name:
            return synthetic_editor(
                request, name, text, "Give the workspace a name.", version
            )
        try:
            plugin_synthetic.save_edit(ctx.conn, name, text, version)
        except plugin_synthetic.Conflict as exc:
            if version is None:
                error = f"{exc}. Choose another name, or edit that board."
                return synthetic_editor(request, name, text, error)
            return synthetic_editor(
                request,
                name,
                text,
                f"{exc}. Your text is below; saving again puts it on top of that version,"
                " which stays in the board's versions.",
                current(ctx, name)["id"],
            )
        except PluginError as exc:
            return synthetic_editor(request, name, text, str(exc), version)
        return Response(status_code=204, headers={"HX-Redirect": f"/s/{quote(name)}"})

    @app.get("/s/{name}", response_class=HTMLResponse)
    def synthetic_board(request: Request, ctx: DB, name: str):
        """Opening a synthetic board rebuilds it first if its definition or the
        boards changed since the last build (lazy; read-only mode never writes)."""
        definition = {"name": name, **current(ctx, name)}
        retired = plugin_synthetic.is_retired(definition["toml"])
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
            parsed = plugin_synthetic.parse(name, definition["toml"])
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
            definition=definition,
            build=build,
            columns=columns,
            verdict=verdict,
            job=job.view() if job else None,
            origin=origin,
            retired=retired,
            pins=plugin_synthetic.pinned(ctx.conn, name),
            pinnable=plugin_synthetic.can_pin(definition["toml"]),
        )

    @app.post("/s/{name}/build")
    def synthetic_rebuild(ctx: DB, name: str):
        """Rebuild a synthetic board now, as a job."""
        if plugin_synthetic.is_retired(current(ctx, name)["toml"]):
            raise HTTPException(400, f"{name!r} is retired; bring it back to build it")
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
        """Make an earlier version of a board current again."""
        try:
            curation.restore(ctx.conn, name, definition_id)
        except curation.CurationError as exc:
            raise HTTPException(404, str(exc)) from exc
        announce_board_change(request, name, "restored an earlier version")
        return Response(status_code=204, headers={"HX-Refresh": "true"})

    @app.get("/s/{name}/history", response_class=HTMLResponse)
    def synthetic_history(request: Request, ctx: DB, name: str):
        """A snapshot board's curation steps, in words."""
        return web.render(
            request,
            "_curation_history.html",
            name=name,
            history=curation.history(ctx.conn, name),
        )

    def compared(ctx: Ctx, name: str) -> dict[str, Any]:
        try:
            return curation.compare(ctx.conn, name)
        except PluginError as exc:  # unknown board, or not a snapshot
            raise HTTPException(400, str(exc)) from exc

    @app.get("/s/{name}/compare", response_class=HTMLResponse)
    def synthetic_compare(request: Request, ctx: DB, name: str):
        """A snapshot against the cards as they are now."""
        return web.render(
            request, "synthetic_compare.html", c=compared(ctx, name), name=name
        )

    @app.post("/s/{name}/compare/embed", response_class=HTMLResponse)
    def synthetic_compare_embed(request: Request, ctx: DB, name: str):
        """Compute the missing vectors of cards new since the snapshot (a visible job)."""
        result = compared(ctx, name)
        profiles = web.profiles_by_name()
        if result["profile"] not in profiles:
            raise HTTPException(404, f"no embedding profile {result['profile']!r}")
        missing = len(result["without_vector"])
        job = web.jobs.submit(
            "embed",
            f"compare-embed|{name}|{missing}|{web.snapshot(ctx.conn)}",
            f"vectors for {missing} new cards on {name!r} ({result['profile']} {result['template']})",
            lambda jc: {
                "embedded": curation.embed_missing(jc.conn, name, profiles, jc.progress)
            },
            {"board": name, "cards": missing},
        )
        return web.render(
            request,
            "_job_poll.html",
            job=job.view(),
            ahead=web.jobs.ahead_of(job),
            reload=True,
        )

    # --- versions, retiring, all pins -------------------------------------------------------

    @app.get("/s/{name}/versions", response_class=HTMLResponse)
    def synthetic_versions(
        request: Request,
        ctx: DB,
        name: str,
        old: int | None = None,
        new: int | None = None,
    ):
        """Every version in words, and the difference between two of them."""
        definition = current(ctx, name)
        old, new = guard(lambda: plugin_synthetic.span(ctx.conn, name, old, new))
        return web.render(
            request,
            "synthetic_versions.html",
            name=name,
            definition=definition,
            retired=plugin_synthetic.is_retired(definition["toml"]),
            history=curation.history(ctx.conn, name),
            diff=plugin_synthetic.diff(ctx.conn, name, old, new).splitlines(),
            old=old,
            new=new,
        )

    @app.post("/s/{name}/retire")
    def synthetic_retire(ctx: DB, name: str, retired: Annotated[bool, Form()] = True):
        """Hide a board from every list, or bring it back; nothing is deleted."""
        current(ctx, name)
        try:
            plugin_synthetic.retire(ctx.conn, name, retired)
        except PluginError as exc:
            raise HTTPException(400, str(exc)) from exc
        log.info("%s %r", "retired" if retired else "brought back", name)
        return Response(status_code=204, headers={"HX-Refresh": "true"})

    @app.get("/s/{name}/pins", response_class=HTMLResponse)
    def synthetic_pins(request: Request, ctx: DB, name: str):
        """Every pin of a board, including those the board itself can't show."""
        return web.render(
            request,
            "synthetic_pins.html",
            name=name,
            pins=guard(lambda: plugin_synthetic.pinned(ctx.conn, name)),
        )

    @app.post("/s/{name}/unpin")
    def synthetic_unpin(
        request: Request,
        ctx: DB,
        name: str,
        card: Annotated[list[str] | None, Form()] = None,
        every: Annotated[bool, Form()] = False,
    ):
        """Take the pins of `card`s off, or with `every` all of them."""
        if every == bool(card):
            raise HTTPException(400, "name the cards to unpin, or ask for every pin")
        current(ctx, name)
        removed = plugin_synthetic.unpin(ctx.conn, name, card, ctx.layer.actor)
        log.info("unpinned %d card(s) on %r", len(removed), name)
        if removed:
            announce_board_change(request, name, f"took {len(removed)} pin(s) off")
        return Response(status_code=204, headers={"HX-Refresh": "true"})
