"""Global search: refs, text and semantic."""

from __future__ import annotations

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ... import query, refs
from ...plugins import semantic
from ...plugins.vectors import DEFAULT_TEMPLATE
from ..deps import DB, Ctx, Web


def register(app: FastAPI, web: Web) -> None:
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
        return web.render(
            request, "search.html", s=found, templates_=semantic.STRATEGIES
        )

    @app.get("/search/semantic", response_class=HTMLResponse)
    def search_semantic(
        request: Request, ctx: DB, q: str, template: str = DEFAULT_TEMPLATE
    ):
        """Semantic results from every embedding profile, side by side (lazy-loaded)."""
        if web.read_only:
            return web.render(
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
        profiles = web.all_profiles()
        job = web.jobs.submit(
            "search",
            f"search|{q}|{template}|{web.snapshot(ctx.conn)}",
            f"semantic search {q[:60]!r} · {template} · {len(profiles)} models",
            lambda jc: {
                "r": semantic.search(
                    jc.conn, profiles, q, template, progress=jc.progress
                )
            },
            {"q": q, "template": template},
        )
        return web.job_partial(request, job, "_semantic_results.html", q=q, reason=None)
