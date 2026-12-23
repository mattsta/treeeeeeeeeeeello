"""The live socket: presence, leases and edits pushed to open pages (see web/live.py)."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from fastapi import FastAPI, WebSocket

from .. import live, views
from ..deps import Web


def describe_op(
    web: Web, conn: sqlite3.Connection, row: sqlite3.Row
) -> list[tuple[list[str], dict]]:
    """One op-log row → the live message for the card it changed: what happened,
    where the card now sits (the card it follows), and its re-rendered tile."""
    op, kind, target = row["op"], row["kind"], row["target_id"]
    payload = json.loads(row["payload"])
    what = None
    if op == "revert":
        original = conn.execute(
            "SELECT kind, target_id FROM local_ops WHERE id = ?",
            (payload["op_id"],),
        ).fetchone()
        if original is None:
            return []
        kind, target, what = original["kind"], original["target_id"], "reverted"
    if kind == "check_item":
        found = conn.execute(
            "SELECT card_id FROM check_items WHERE id = ?", (target,)
        ).fetchone()
        if found is None:
            return []
        card_id, what = found[0], what or "checked"
    elif kind == "card":
        card_id = target
    else:
        return []
    if what is None:
        fields = set(payload)
        what = {"create_card": "created", "note": "noted"}.get(op) or (
            "moved"
            if fields & {"list_id", "pos"}
            else ("archived" if payload.get("closed") else "unarchived")
            if "closed" in fields
            else "edited"
        )
    card = conn.execute(
        "SELECT id, board_id, list_id, closed, pos FROM eff_cards WHERE id = ?",
        (card_id,),
    ).fetchone()
    # sqlite3.Row has no .get, and stores from before live boards lack the column
    session = dict(row).get("session")
    actor = row["actor"]
    name = (
        actor.split(":", 1)[1]
        if actor.startswith("web:")
        else ("CLI" if actor == "cli" else actor)
    )
    by = {"client": session, "name": name, "colour": live.colour_for(name)}
    if session and (client := web.hub.clients.get(session)) is not None:
        by = client.who()
    message: dict[str, Any] = {
        "type": "op",
        "what": what,
        "card": card_id,
        "by": by,
        "fields": sorted(payload) if op == "update" else [],
        "board": card["board_id"] if card else row["board_id"],
    }
    if card is None:  # a reset local card no longer exists
        message |= {
            "visible": False,
            "tile": None,
            "list": None,
            "after": None,
            "closed": True,
        }
    else:
        after = None
        if not card["closed"]:
            prev = conn.execute(
                "SELECT id FROM eff_cards WHERE list_id = ? AND closed = 0 AND pos < ?"
                " ORDER BY pos DESC LIMIT 1",
                (card["list_id"], card["pos"]),
            ).fetchone()
            after = prev[0] if prev else None
        tile = web.templates.get_template("_card_tile.html").render(
            card=views.card_tile(conn, card_id)
        )
        message |= {
            "visible": not card["closed"],
            "closed": bool(card["closed"]),
            "tile": tile,
            "list": card["list_id"],
            "after": after,
        }
    return [([f"board:{message['board']}", f"card:{card_id}"], message)]


def register(app: FastAPI, web: Web) -> None:
    @app.websocket("/live")
    async def live_socket(ws: WebSocket):
        """Presence, field leases, drags, cursors and committed changes (LIVE.md)."""
        await web.hub.serve(ws)

    @app.get("/live/status.json")
    def live_status():
        """Who is connected, to which rooms, holding which leases."""
        return web.hub.status()
