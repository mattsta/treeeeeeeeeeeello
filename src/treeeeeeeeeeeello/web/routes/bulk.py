"""Bulk actions on selected cards (report lists, explorer workbench)."""

from __future__ import annotations

from typing import Annotated

from fastapi import FastAPI, Form, Query, Request
from fastapi.responses import JSONResponse

from ... import bulk, query
from ...local import LocalError
from .. import live
from ..deps import DB, Web, guard, live_client, log


def register(app: FastAPI, web: Web) -> None:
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

        def not_being_edited(card_id: str) -> None:
            try:
                web.hub.check([f"card:{card_id}:position"], live_client(request))
            except live.Locked as exc:
                raise LocalError(str(exc)) from exc

        result = guard(
            lambda: bulk.run(
                ctx.layer,
                op,
                cards,
                list_id=list_id,
                text=text,
                check=not_being_edited,
            )
        )
        log.info(
            "bulk %s: %d done, %d skipped",
            op,
            len(result["done"]),
            len(result["skipped"]),
        )
        return JSONResponse(result, headers={"HX-Trigger": "localChanged"})

    @app.post("/cards/bulk/undo")
    def cards_bulk_undo(ctx: DB, ops: Annotated[list[int], Form()]):
        """Revert the ops of one bulk step (newest first); already-reverted ones are skipped."""
        return JSONResponse(
            bulk.undo(ctx.layer, ops), headers={"HX-Trigger": "localChanged"}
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
