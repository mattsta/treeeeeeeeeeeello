"""Bulk actions on selected cards (report lists, explorer workbench)."""

from __future__ import annotations

from typing import Annotated

from fastapi import FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from ... import query
from ...local import LocalError
from .. import live
from ..deps import DB, Web, live_client, log


def register(app: FastAPI, web: Web) -> None:
    BULK_OPS = {"archive", "unarchive", "note", "move"}

    @app.post("/cards/bulk")
    def cards_bulk(
        request: Request,
        ctx: DB,
        op: Annotated[str, Form()],
        cards: Annotated[list[str], Form()],
        list_id: Annotated[str | None, Form()] = None,
        text: Annotated[str | None, Form()] = None,
    ):
        """One step applied to many cards: one op per card (each broadcast live, each
        revertible), lease-checked per card. Cards that can't take the step are
        skipped with the reason; the op ids come back for Undo."""
        if op not in BULK_OPS:
            raise HTTPException(
                400, f"unknown bulk step {op!r}; one of {sorted(BULK_OPS)}"
            )
        if op == "note" and not (text or "").strip():
            raise HTTPException(400, "a note needs text")
        if op == "move" and not list_id:
            raise HTTPException(400, "choose a list to move to")
        target_board = None
        if op == "move":
            row = ctx.conn.execute(
                "SELECT board_id FROM lists WHERE id = ?", (list_id,)
            ).fetchone()
            if row is None:
                raise HTTPException(404, f"no list {list_id!r}")
            target_board = row[0]
        done, skipped = [], []
        for card_id in dict.fromkeys(cards):  # each card once, in the order given
            try:
                current = ctx.layer.card(card_id)
                if op in ("archive", "unarchive", "move"):
                    web.hub.check([f"card:{card_id}:position"], live_client(request))
                if op == "archive":
                    if current["closed"]:
                        raise LocalError("already archived")
                    op_id = ctx.layer.update("card", card_id, closed=1)
                elif op == "unarchive":
                    if not current["closed"]:
                        raise LocalError("not archived")
                    op_id = ctx.layer.update("card", card_id, closed=0)
                elif op == "note":
                    op_id = ctx.layer.add_note(card_id, text or "")
                else:
                    if current["board_id"] != target_board:
                        raise LocalError("on another board than that list")
                    if current["list_id"] == list_id:
                        raise LocalError("already in that list")
                    last = ctx.conn.execute(
                        "SELECT id FROM eff_cards WHERE list_id = ? AND closed = 0"
                        " ORDER BY pos DESC LIMIT 1",
                        (list_id,),
                    ).fetchone()
                    op_id = ctx.layer.move_card(
                        card_id, list_id, last[0] if last else None, None
                    )
                done.append({"card": card_id, "op": op_id})
            except live.Locked as exc:
                skipped.append({"card": card_id, "reason": str(exc)})
            except (LookupError, LocalError) as exc:
                skipped.append({"card": card_id, "reason": str(exc)})
        log.info("bulk %s: %d done, %d skipped", op, len(done), len(skipped))
        return JSONResponse(
            {
                "op": op,
                "done": done,
                "skipped": skipped,
                "ops": [d["op"] for d in done],
            },
            headers={"HX-Trigger": "localChanged"},
        )

    @app.post("/cards/bulk/undo")
    def cards_bulk_undo(ctx: DB, ops: Annotated[list[int], Form()]):
        """Revert the ops of one bulk step (newest first); already-reverted ones are skipped."""
        reverted, skipped = [], []
        for op_id in sorted(set(ops), reverse=True):
            try:
                ctx.layer.revert(op_id)
                reverted.append(op_id)
            except (LookupError, LocalError) as exc:
                skipped.append({"op": op_id, "reason": str(exc)})
        return JSONResponse(
            {"reverted": reverted, "skipped": skipped},
            headers={"HX-Trigger": "localChanged"},
        )

    @app.get("/cards/lists.json")
    def cards_lists(ctx: DB, cards: Annotated[list[str], Query()]):
        """Where selected cards can be moved: the lists of their board, if they share one."""
        marks = ", ".join("?" for _ in cards)
        boards = {
            r[0]
            for r in ctx.conn.execute(
                f"SELECT DISTINCT board_id FROM eff_cards WHERE id IN ({marks})", cards
            )
        }
        if len(boards) != 1:
            return {
                "board": None,
                "lists": [],
                "reason": f"the selection spans {len(boards)} boards; "
                "moving works within one board",
            }
        board = boards.pop()
        return {
            "board": board,
            "lists": query.rows(
                ctx.conn,
                "SELECT id, name FROM lists WHERE board_id = ?"
                " AND closed = 0 ORDER BY pos",
                (board,),
            ),
        }
