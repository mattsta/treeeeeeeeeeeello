"""Local edits layered over the read-only Trello mirror.

Every edit is appended to `local_ops`; `local_patches` is refolded from the
log after each write, and the `eff_*` views apply patches over the mirror.
Nothing here writes to mirror tables, and sync never writes here, so a resync
simply moves the "Trello" side of every comparison forward.
"""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from importlib import resources
from pathlib import Path
from typing import Any

from .refs import HEX_SUFFIX_RE
from .store import connect, utcnow

POS_STEP = 65536.0

# Editable fields per kind → mirror column that holds Trello's value.
EDITABLE = {
    "card": {
        "name": "name",
        "description": "description",
        "closed": "closed",
        "list_id": "list_id",
        "pos": "pos",
    },
    "check_item": {"state": "state"},
}
MIRROR_TABLE = {"card": "cards", "check_item": "check_items"}

Record = dict[str, Any]


class LocalError(ValueError):
    pass


class LocalNotFound(LocalError, LookupError):
    pass


def layer_is_current(conn: sqlite3.Connection) -> bool:
    """Whether the store's views are the ones this version defines."""
    wanted = re.findall(
        r"^(CREATE VIEW (\w+) .*?);$",
        resources.files(__package__).joinpath("local_schema.sql").read_text(),
        re.DOTALL | re.MULTILINE,
    )
    have = dict(conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'view'"))
    return all(have.get(name) == sql for sql, name in wanted)


def ensure_layer(db_path: Path) -> None:
    """Give a store that was synced or imported but never opened for editing its
    edit layer, and an older store the current views: readers of the effective
    state (the eff_* views) need them."""
    conn = connect(db_path)
    try:
        if not layer_is_current(conn):
            LocalLayer(conn)
    finally:
        conn.close()


class LocalLayer:
    def __init__(
        self,
        conn: sqlite3.Connection,
        actor: str = "local",
        init_schema: bool = True,
        session: str | None = None,
    ):
        self.conn = conn
        self.actor = actor
        self.session = (
            session  # live client id of the web page making edits (see web/live.py)
        )
        if init_schema:
            conn.executescript(
                resources.files(__package__).joinpath("local_schema.sql").read_text()
            )
            columns = {r[1] for r in conn.execute("PRAGMA table_info(local_ops)")}
            if "session" not in columns:  # stores created before live boards
                conn.execute("ALTER TABLE local_ops ADD COLUMN session TEXT")
                conn.commit()

    @contextmanager
    def _tx(self) -> Iterator[None]:
        try:
            yield
            self.conn.commit()
        except BaseException:
            self.conn.rollback()
            raise

    # --- reads -------------------------------------------------------------------

    def card(self, card_id: str) -> Record:
        row = self.conn.execute(
            "SELECT * FROM eff_cards WHERE id = ?", (card_id,)
        ).fetchone()
        if row is None:
            raise LocalNotFound(f"no card {card_id!r}")
        return dict(row)

    def _mirror(self, kind: str, object_id: str, fields: list[str]) -> Record:
        cols = [EDITABLE[kind][f] for f in fields]
        row = self.conn.execute(
            f"SELECT {', '.join(cols)} FROM {MIRROR_TABLE[kind]} WHERE id = ?",
            (object_id,),
        ).fetchone()
        return dict(zip(fields, row)) if row else {}

    def notes(self, card_id: str) -> list[Record]:
        reverted = self._reverted()
        return [
            {
                "id": r["id"],
                "at": r["at"],
                "actor": r["actor"],
                "text": json.loads(r["payload"])["text"],
            }
            for r in self.conn.execute(
                "SELECT * FROM local_ops WHERE op = 'note' AND target_id = ? ORDER BY id",
                (card_id,),
            )
            if r["id"] not in reverted
        ]

    def ops(self, limit: int = 200, target_id: str | None = None) -> list[Record]:
        reverted = self._reverted()
        where, params = ("WHERE target_id = ?", [target_id]) if target_id else ("", [])
        out = []
        for r in self.conn.execute(
            f"SELECT * FROM local_ops {where} ORDER BY id DESC LIMIT ?",
            [*params, limit],
        ):
            rec = dict(r)
            rec["payload"] = json.loads(rec["payload"])
            rec["base"] = json.loads(rec["base"])
            rec["reverted"] = rec["id"] in reverted
            out.append(rec)
        return out

    def pending(self, board_id: str | None = None) -> list[Record]:
        """Every field whose local value differs from Trello's, with Trello's current
        value and whether Trello changed it after the local edit was made. An edit
        undone by hand, or since made in Trello too, has nothing pending."""
        where, params = ("WHERE p.board_id = ?", [board_id]) if board_id else ("", [])
        out = []
        for p in self.conn.execute(
            f"SELECT * FROM local_patches p {where} ORDER BY last_op_id DESC", params
        ):
            patch = json.loads(p["patch"])
            base = self._base_for(p["kind"], p["id"])
            mirror = (
                {}
                if p["is_new"]
                else self._mirror(p["kind"], p["id"], [f for f in patch if f != "new"])
            )
            label = self._label(p["kind"], p["id"])
            row = {
                "kind": p["kind"],
                "id": p["id"],
                "board_id": p["board_id"],
                "label": label,
                "is_new": bool(p["is_new"]),
            }
            if p["is_new"]:  # one row for a local-only object, not one per field
                out.append(
                    {
                        **row,
                        "field": "created",
                        "local": f"in {self._list_name(patch.get('list_id'))}",
                        "trello": None,
                        "base": None,
                        "trello_moved": False,
                    }
                )
                continue
            for field, local_value in patch.items():
                trello, base_value = mirror.get(field), base.get(field)
                if field in mirror and local_value == trello:
                    continue
                if field == "list_id":
                    local_value, trello, base_value = (
                        self._list_name(local_value),
                        self._list_name(trello),
                        self._list_name(base_value),
                    )
                out.append(
                    {
                        **row,
                        "field": "list" if field == "list_id" else field,
                        "local": local_value,
                        "trello": trello,
                        "base": base_value,
                        "trello_moved": field in base
                        and base[field] != mirror.get(field),
                    }
                )
        return out

    def _list_name(self, list_id: str | None) -> str | None:
        if list_id is None:
            return None
        row = self.conn.execute(
            "SELECT name FROM lists WHERE id = ?", (list_id,)
        ).fetchone()
        return row[0] if row else list_id

    def _label(self, kind: str, object_id: str) -> str:
        if kind == "card":
            row = self.conn.execute(
                "SELECT name FROM eff_cards WHERE id = ?", (object_id,)
            ).fetchone()
        else:
            row = self.conn.execute(
                "SELECT name FROM check_items WHERE id = ?", (object_id,)
            ).fetchone()
        return row[0] if row else object_id

    def _base_for(self, kind: str, object_id: str) -> Record:
        """Mirror values captured by the earliest active op per field."""
        reverted = self._reverted()
        base: Record = {}
        for r in self.conn.execute(
            "SELECT id, base FROM local_ops WHERE kind = ? AND target_id = ? AND op = 'update' ORDER BY id",
            (kind, object_id),
        ):
            if r["id"] not in reverted:
                for field, value in json.loads(r["base"]).items():
                    base.setdefault(field, value)
        return base

    def _reverted(self) -> set[int]:
        return {
            json.loads(r[0])["op_id"]
            for r in self.conn.execute(
                "SELECT payload FROM local_ops WHERE op = 'revert'"
            )
        }

    # --- writes ------------------------------------------------------------------

    def _append(
        self,
        op: str,
        kind: str,
        target_id: str,
        board_id: str | None,
        payload: Record,
        base: Record,
    ) -> int:
        with self._tx():
            cur = self.conn.execute(
                "INSERT INTO local_ops (at, actor, op, kind, target_id, board_id, payload, base, session)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    utcnow(),
                    self.actor,
                    op,
                    kind,
                    target_id,
                    board_id,
                    json.dumps(payload),
                    json.dumps(base),
                    self.session,
                ),
            )
            if op == "revert":  # the patch that changes is the reverted op's object
                original = self.conn.execute(
                    "SELECT kind, target_id FROM local_ops WHERE id = ?",
                    (payload["op_id"],),
                ).fetchone()
                self._refold_one(original["kind"], original["target_id"])
            elif op != "note":  # notes are not patches
                self._refold_one(kind, target_id)
        return int(cur.lastrowid or 0)

    def update(self, kind: str, object_id: str, **fields: Any) -> int:
        unknown = set(fields) - set(EDITABLE[kind])
        if unknown:
            raise LocalError(f"not editable on {kind}: {', '.join(sorted(unknown))}")
        if kind == "card":
            board_id = self.card(object_id)["board_id"]
        else:
            row = self.conn.execute(
                "SELECT c.board_id FROM check_items i JOIN cards c ON c.id = i.card_id WHERE i.id = ?",
                (object_id,),
            ).fetchone()
            if row is None:
                raise LocalNotFound(f"no check item {object_id!r}")
            board_id = row[0]
        return self._append(
            "update",
            kind,
            object_id,
            board_id,
            fields,
            self._mirror(kind, object_id, list(fields)),
        )

    def create_card(self, list_id: str, name: str) -> str:
        row = self.conn.execute(
            "SELECT board_id FROM lists WHERE id = ?", (list_id,)
        ).fetchone()
        if row is None:
            raise LocalNotFound(f"no list {list_id!r}")
        top = self.conn.execute(
            "SELECT max(pos) FROM eff_cards WHERE list_id = ? AND closed = 0",
            (list_id,),
        ).fetchone()[0]
        card_id = f"local-{uuid.uuid4().hex[:12]}"
        self._append(
            "create_card",
            "card",
            card_id,
            row[0],
            {
                "list_id": list_id,
                "name": name.strip(),
                "pos": (top or 0) + POS_STEP,
                "description": "",
            },
            {},
        )
        return card_id

    def move_card(
        self, card_id: str, list_id: str, prev_id: str | None, next_id: str | None
    ) -> int:
        """Place a card between two neighbours (either may be None) in `list_id`."""

        def pos_of(other: str | None) -> float | None:
            if not other:
                return None
            row = self.conn.execute(
                "SELECT pos FROM eff_cards WHERE id = ?", (other,)
            ).fetchone()
            return row[0] if row else None

        before, after = pos_of(prev_id), pos_of(next_id)
        if before is not None and after is not None:
            pos = (before + after) / 2
        elif after is not None:
            pos = after / 2
        elif before is not None:
            pos = before + POS_STEP
        else:
            pos = POS_STEP
        return self.update("card", card_id, list_id=list_id, pos=pos)

    def place_card(
        self, card_id: str, list_id: str, position: int | None = None
    ) -> int:
        """Move a card to the bottom of a list, or to a 1-based place in it
        (counted without the card itself; past the end means the bottom)."""
        if position is not None and position < 1:
            raise LocalError("positions in a list start at 1")
        others = [
            r[0]
            for r in self.conn.execute(
                "SELECT id FROM eff_cards WHERE list_id = ? AND closed = 0 AND id != ?"
                " ORDER BY pos",
                (list_id, card_id),
            )
        ]
        at = len(others) if position is None else min(position - 1, len(others))
        return self.move_card(
            card_id,
            list_id,
            others[at - 1] if at else None,
            others[at] if at < len(others) else None,
        )

    def find_check_item(self, ref: str, card_id: str | None = None) -> Record:
        """A checklist item by id or unique id suffix, or by name on one card."""
        where, params = "i.id = ?", [ref]
        if HEX_SUFFIX_RE.match(ref.lower()):
            where, params = f"({where} OR i.id LIKE ?)", [ref, f"%{ref.lower()}"]
        if card_id is not None:
            where = f"i.card_id = ? AND ({where} OR i.name = ? COLLATE NOCASE)"
            params = [card_id, *params, ref]
        found = [
            dict(r)
            for r in self.conn.execute(
                "SELECT i.id, i.name, i.state, i.card_id, k.name AS checklist"
                " FROM eff_check_items i JOIN checklists k ON k.id = i.checklist_id"
                f" WHERE k.deleted = 0 AND {where} ORDER BY k.pos, i.pos",
                params,
            )
        ]
        exact = [r for r in found if r["id"] == ref]
        if len(exact or found) == 1:
            return (exact or found)[0]
        if not found:
            where_ = (
                " on that card" if card_id else " (to use its name, say which card)"
            )
            raise LocalNotFound(f"no checklist item {ref!r}{where_}")
        raise LocalError(
            f"{ref!r} matches {len(found)} checklist items; use one of these ids: "
            + ", ".join(f"{r['id']} ({r['name']}, in {r['checklist']})" for r in found)
        )

    def toggle_check_item(self, item_id: str) -> int:
        row = self.conn.execute(
            "SELECT state FROM eff_check_items WHERE id = ?", (item_id,)
        ).fetchone()
        if row is None:
            raise LocalNotFound(f"no check item {item_id!r}")
        return self.update(
            "check_item",
            item_id,
            state="incomplete" if row[0] == "complete" else "complete",
        )

    def add_note(self, card_id: str, text: str) -> int:
        board_id = self.card(card_id)["board_id"]
        return self._append(
            "note", "card", card_id, board_id, {"text": text.strip()}, {}
        )

    def revert(self, op_id: int) -> int:
        row = self.conn.execute(
            "SELECT op, board_id FROM local_ops WHERE id = ?", (op_id,)
        ).fetchone()
        if row is None:
            raise LocalNotFound(f"no local op {op_id}")
        if row["op"] == "revert":
            raise LocalError(
                "a revert cannot itself be reverted; redo the edit instead"
            )
        if op_id in self._reverted():
            raise LocalError(f"op {op_id} is already reverted")
        return self._append(
            "revert", "op", str(op_id), row["board_id"], {"op_id": op_id}, {}
        )

    def reset(self, kind: str, object_id: str) -> int:
        """Revert every active op on one object, returning it to Trello's state."""
        reverted = self._reverted()
        ids = [
            r[0]
            for r in self.conn.execute(
                "SELECT id FROM local_ops WHERE kind = ? AND target_id = ? AND op != 'note' ORDER BY id DESC",
                (kind, object_id),
            )
            if r[0] not in reverted
        ]
        for op_id in ids:
            self.revert(op_id)
        return len(ids)

    # --- fold --------------------------------------------------------------------

    def _refold_one(self, kind: str, object_id: str) -> None:
        """Rebuild one object's patch from its own ops (indexed by kind + target):
        a write costs the same however long the op log grows. Same fold as _refold."""
        ops = self.conn.execute(
            "SELECT id, op, board_id, payload FROM local_ops"
            " WHERE kind = ? AND target_id = ? AND op IN ('create_card', 'update') ORDER BY id",
            (kind, object_id),
        ).fetchall()
        reverted = (
            {
                int(r[0])
                for r in self.conn.execute(
                    f"SELECT target_id FROM local_ops WHERE kind = 'op' AND op = 'revert'"
                    f" AND target_id IN ({', '.join('?' for _ in ops)})",
                    [str(r["id"]) for r in ops],
                )
            }
            if ops
            else set()
        )
        entry: Record | None = None
        for r in ops:
            if r["id"] in reverted:
                continue
            entry = entry or {
                "board_id": r["board_id"],
                "is_new": 0,
                "patch": {},
                "last": 0,
            }
            if r["op"] == "create_card":
                entry["is_new"] = 1
            entry["patch"].update(json.loads(r["payload"]))
            entry["last"] = r["id"]
        self.conn.execute(
            "DELETE FROM local_patches WHERE kind = ? AND id = ?", (kind, object_id)
        )
        if entry is not None:
            self.conn.execute(
                "INSERT INTO local_patches (kind, id, board_id, patch, is_new, last_op_id) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    kind,
                    object_id,
                    entry["board_id"],
                    json.dumps(entry["patch"]),
                    entry["is_new"],
                    entry["last"],
                ),
            )

    def _fold_all(self) -> list[tuple]:
        """Every patch row as the whole op log folds it (the reference for local_patches)."""
        reverted = self._reverted()
        patches: dict[tuple[str, str], Record] = {}
        for r in self.conn.execute(
            "SELECT id, op, kind, target_id, board_id, payload FROM local_ops"
            " WHERE op IN ('create_card', 'update') ORDER BY id"
        ):
            if r["id"] in reverted:
                continue
            key = (r["kind"], r["target_id"])
            entry = patches.setdefault(
                key, {"board_id": r["board_id"], "is_new": 0, "patch": {}, "last": 0}
            )
            if r["op"] == "create_card":
                entry["is_new"] = 1
            entry["patch"].update(json.loads(r["payload"]))
            entry["last"] = r["id"]
        # A patched existing object whose op set reverted to nothing drops out naturally.
        return [
            (k, i, e["board_id"], json.dumps(e["patch"]), e["is_new"], e["last"])
            for (k, i), e in patches.items()
        ]

    def _refold(self) -> None:
        """Rebuild all of local_patches from the op log (a full check: equals the sum
        of _refold_one over every object)."""
        rows = self._fold_all()
        self.conn.execute("DELETE FROM local_patches")
        self.conn.executemany(
            "INSERT INTO local_patches (kind, id, board_id, patch, is_new, last_op_id) VALUES (?, ?, ?, ?, ?, ?)",
            rows,
        )

    def verify(self) -> list[str]:
        """Differences between local_patches and a full fold of the op log (none expected).
        Read-only; `repair()` rewrites the table from the log."""
        want = {(r[0], r[1]): r for r in self._fold_all()}
        have = {
            (r[0], r[1]): tuple(r)
            for r in self.conn.execute(
                "SELECT kind, id, board_id, patch, is_new, last_op_id FROM local_patches"
            )
        }
        out = [f"{k[0]} {k[1]}: missing" for k in want.keys() - have.keys()]
        out += [f"{k[0]} {k[1]}: not in the op log" for k in have.keys() - want.keys()]
        out += [
            f"{k[0]} {k[1]}: differs"
            for k in want.keys() & have.keys()
            if json.loads(want[k][3]) != json.loads(have[k][3])
            or want[k][4:] != have[k][4:]
        ]
        return sorted(out)

    def repair(self) -> int:
        """Rewrite local_patches from the op log; returns how many rows differed."""
        with self._tx():
            if (
                not self.conn.in_transaction
            ):  # an edit made meanwhile must wait, not be lost
                self.conn.execute("BEGIN IMMEDIATE")
            differences = len(self.verify())
            self._refold()
        return differences
