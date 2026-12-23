"""One card: its panel and every local edit to it."""

from __future__ import annotations

from typing import Annotated

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, Response

from .. import views
from ..deps import DB, Ctx, Web, guard, is_htmx


def register(app: FastAPI, web: Web) -> None:
    def card_update(
        request: Request, ctx: Ctx, card_id: str, relayout: bool = False
    ) -> HTMLResponse:
        """Re-rendered panel plus the board tile swapped out-of-band. `relayout`
        also re-fetches the columns (the card changed list or visibility)."""
        return web.render(
            request,
            "_card_update.html",
            card=views.card_panel(ctx.conn, ctx.layer, card_id),
            tile=views.card_tile(ctx.conn, card_id),
            headers={
                "HX-Trigger": "localChanged, boardChanged"
                if relayout
                else "localChanged"
            },
        )

    @app.get("/c/{card_id}", response_class=HTMLResponse)
    def card(request: Request, ctx: DB, card_id: str):
        """The card panel: everything known about one card."""
        detail = guard(lambda: views.card_panel(ctx.conn, ctx.layer, card_id))
        return web.render(
            request,
            "_card_panel.html" if is_htmx(request) else "card.html",
            card=detail,
        )

    @app.post("/c/{card_id}/edit", response_class=HTMLResponse)
    def edit_card(
        request: Request,
        ctx: DB,
        card_id: str,
        name: Annotated[str, Form()],
        description: Annotated[str, Form()] = "",
    ):
        """Change a card's name or description locally."""
        current = guard(lambda: ctx.layer.card(card_id))
        changed = {
            k: v
            for k, v in (("name", name.strip()), ("description", description))
            if v != (current[k] or "")
        }
        if changed:
            web.leased(request, card_id, *changed)
            guard(lambda: ctx.layer.update("card", card_id, **changed))
        return card_update(request, ctx, card_id)

    @app.post("/c/{card_id}/archive", response_class=HTMLResponse)
    def archive_card(request: Request, ctx: DB, card_id: str):
        """Archive or unarchive a card locally."""
        current = guard(lambda: ctx.layer.card(card_id))
        web.leased(request, card_id, "position")
        ctx.layer.update("card", card_id, closed=0 if current["closed"] else 1)
        return card_update(request, ctx, card_id, relayout=True)

    @app.post("/c/{card_id}/move-to", response_class=HTMLResponse)
    def move_card_to_list(
        request: Request, ctx: DB, card_id: str, list_id: Annotated[str, Form()]
    ):
        """Panel move: to the bottom of another list."""
        current = guard(lambda: ctx.layer.card(card_id))
        if list_id != current["list_id"]:
            web.leased(request, card_id, "position")
            guard(lambda: ctx.layer.place_card(card_id, list_id))
        return card_update(request, ctx, card_id, relayout=True)

    @app.post("/c/{card_id}/move")
    def move_card(
        request: Request,
        ctx: DB,
        card_id: str,
        list_id: Annotated[str, Form()],
        prev_id: Annotated[str, Form()] = "",
        next_id: Annotated[str, Form()] = "",
    ):
        """Place a card between two others, as a drag does."""
        web.leased(request, card_id, "position")
        guard(
            lambda: ctx.layer.move_card(
                card_id, list_id, prev_id or None, next_id or None
            )
        )
        return Response(status_code=204, headers={"HX-Trigger": "localChanged"})

    @app.post("/c/{card_id}/note", response_class=HTMLResponse)
    def add_note(request: Request, ctx: DB, card_id: str, text: Annotated[str, Form()]):
        """Add a local note to a card."""
        if text.strip():
            guard(lambda: ctx.layer.add_note(card_id, text))
        return card_update(request, ctx, card_id)

    @app.post("/c/{card_id}/reset", response_class=HTMLResponse)
    def reset_card(request: Request, ctx: DB, card_id: str):
        """Undo every local edit on a card."""
        web.leased(request, card_id, "name", "description", "position")
        guard(lambda: ctx.layer.reset("card", card_id))
        if card_id.startswith("local-"):  # a reset local card no longer exists
            return HTMLResponse(
                "", headers={"HX-Trigger": "localChanged, boardChanged, closePanel"}
            )
        return card_update(request, ctx, card_id, relayout=True)

    @app.post("/check/{item_id}/toggle", response_class=HTMLResponse)
    def toggle_check(request: Request, ctx: DB, item_id: str):
        """Tick or untick a checklist item locally."""
        guard(lambda: ctx.layer.toggle_check_item(item_id))
        card_id = ctx.conn.execute(
            "SELECT card_id FROM check_items WHERE id = ?", (item_id,)
        ).fetchone()[0]
        return card_update(request, ctx, card_id)

    @app.post("/l/{list_id}/cards", response_class=HTMLResponse)
    def create_card(
        request: Request, ctx: DB, list_id: str, name: Annotated[str, Form()]
    ):
        """Create a card that exists only here."""
        if not name.strip():
            return Response(status_code=204)
        card_id = guard(lambda: ctx.layer.create_card(list_id, name))
        return web.render(
            request,
            "_card_tile.html",
            card=views.card_tile(ctx.conn, card_id),
            headers={"HX-Trigger": "localChanged"},
        )
