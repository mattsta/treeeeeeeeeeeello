"""The local edit layer: the incremental fold equals a full rebuild from the op log."""

from __future__ import annotations

import random
from pathlib import Path

from treeeeeeeeeeeello.local import LocalError, LocalLayer
from treeeeeeeeeeeello.store import Store

from .test_report import seed


def patches(layer: LocalLayer) -> list[tuple]:
    return sorted(
        tuple(r)
        for r in layer.conn.execute(
            "SELECT kind, id, board_id, patch, is_new, last_op_id FROM local_patches"
        )
    )


def test_incremental_fold_equals_full_rebuild(tmp_path: Path) -> None:
    store = Store(tmp_path / "store.sqlite3")
    layer = LocalLayer(store.conn, actor="test")
    seed(store.conn)
    rng = random.Random(7)
    cards = ["c1", "c2", "c3", "c4", "c5", "c6"]
    ops: list[int] = []
    for step in range(300):
        choice = rng.random()
        try:
            if choice < 0.35:
                ops.append(layer.update("card", rng.choice(cards), name=f"name {step}"))
            elif choice < 0.55:
                ops.append(
                    layer.move_card(
                        rng.choice(cards), rng.choice(["l1", "l2", "l3"]), None, None
                    )
                )
            elif choice < 0.65:
                ops.append(layer.toggle_check_item(rng.choice(["i1", "i2", "i3"])))
            elif choice < 0.72:
                cards.append(layer.create_card(rng.choice(["l1", "l2"]), f"new {step}"))
            elif choice < 0.80:
                layer.add_note(rng.choice(cards), f"note {step}")
            elif ops:
                layer.revert(rng.choice(ops))
        except LocalError:
            pass  # e.g. reverting an op twice: refused, nothing written
    incremental = patches(layer)
    layer._refold()
    assert incremental == patches(layer)
    assert len(incremental) > 5


def test_an_edit_undone_by_hand_is_not_pending(tmp_path: Path) -> None:
    store = Store(tmp_path / "store.sqlite3")
    layer = LocalLayer(store.conn, actor="test")
    seed(store.conn)
    layer.toggle_check_item("i2")
    layer.update("card", "c1", name="other", description="new")
    assert {p["field"] for p in layer.pending()} == {"state", "name", "description"}
    layer.toggle_check_item("i2")
    layer.update("card", "c1", name="card c1")
    assert [p["field"] for p in layer.pending()] == ["description"]
    assert not layer.verify()
