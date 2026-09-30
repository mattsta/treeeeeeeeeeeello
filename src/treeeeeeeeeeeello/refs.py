"""One way to refer to things, everywhere.

Every command and filter that takes a board, list, card, label, or member
accepts the same reference forms, tried in this order:

    exact Trello id        64f0c2a19b3d5e7f81a2c4d6
    shortLink              aB3dE5gH            (boards and cards)
    trello.com URL         https://trello.com/c/aB3dE5gH/...
    name                   "product roadmap"   (case-insensitive; username for members)
    unique id suffix       a2c4d6              (≥ 6 hex chars; suffixes are more
                                                unique than prefixes because
                                                Trello ids start with a timestamp)

Filters (`resolve_many`) accept every match, so `--list Doing` means "every
list named Doing" unless narrowed by `--board`. Single-entity lookups
(`resolve_one`) require exactly one match and list the candidates otherwise.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass

HEX_SUFFIX_RE = re.compile(r"^[0-9a-f]{6,24}$")
URL_RE = re.compile(r"trello\.com/[bc]/([A-Za-z0-9]+)")


@dataclass(frozen=True)
class Entity:
    table: str
    label: str
    name_columns: tuple[str, ...]
    short_link: bool
    board_column: str | None


ENTITIES = {
    "board": Entity("boards", "board", ("name",), True, None),
    "list": Entity("lists", "list", ("name",), False, "board_id"),
    "card": Entity("cards", "card", ("name",), True, "board_id"),
    "label": Entity("labels", "label", ("name", "color"), False, "board_id"),
    "member": Entity("members", "member", ("username", "full_name"), False, None),
}


class RefError(LookupError):
    pass


def display_ref(kind: str, object_id: str, short_link: str | None = None) -> str:
    """The shortest reference that round-trips through the resolver."""
    return short_link if ENTITIES[kind].short_link and short_link else object_id


def resolve_many(
    conn: sqlite3.Connection, kind: str, ref: str, board_ids: list[str] | None = None
) -> list[str]:
    """Ids matching `ref`, optionally restricted to the given boards. Empty = no match."""
    entity = ENTITIES[kind]
    ref = ref.strip()
    if url := URL_RE.search(ref):
        ref = url.group(1)

    scope, scope_params = "", []
    if board_ids and entity.board_column:
        scope = f" AND {entity.board_column} IN ({', '.join('?' for _ in board_ids)})"
        scope_params = list(board_ids)
    live = " AND deleted = 0" if kind in ("board", "list", "card", "label") else ""

    def ids(where: str, params: list[str]) -> list[str]:
        sql = f"SELECT id FROM {entity.table} WHERE ({where}){live}{scope}"
        return [row[0] for row in conn.execute(sql, [*params, *scope_params])]

    if found := ids("id = ?", [ref]):
        return found
    if entity.short_link and (found := ids("short_link = ?", [ref])):
        return found
    name_match = " OR ".join(f"{col} = ? COLLATE NOCASE" for col in entity.name_columns)
    if found := ids(name_match, [ref] * len(entity.name_columns)):
        return found
    if HEX_SUFFIX_RE.match(ref.lower()):
        return ids("id LIKE ?", [f"%{ref.lower()}"])
    return []


def resolve_one(
    conn: sqlite3.Connection, kind: str, ref: str, board_ids: list[str] | None = None
) -> str:
    found = resolve_many(conn, kind, ref, board_ids)
    if len(found) == 1:
        return found[0]
    label = ENTITIES[kind].label
    if not found:
        raise RefError(f"no {label} matching {ref!r}")
    raise RefError(
        f"{ref!r} matches {len(found)} {label}s; use one of: "
        + ", ".join(describe(conn, kind, found))
    )


def describe(conn: sqlite3.Connection, kind: str, ids: list[str]) -> list[str]:
    """Human-readable `ref (name, on board)` strings for ambiguity errors."""
    entity = ENTITIES[kind]
    out = []
    for object_id in ids[:10]:
        short = "short_link" if entity.short_link else "NULL"
        board = (
            f"(SELECT name FROM boards b WHERE b.id = t.{entity.board_column})"
            if entity.board_column
            else "NULL"
        )
        row = conn.execute(
            f"SELECT {entity.name_columns[0]}, {short}, {board} FROM {entity.table} t WHERE id = ?",
            (object_id,),
        ).fetchone()
        name, short_link, board_name = row
        where = f" on {board_name}" if board_name else ""
        out.append(f"{display_ref(kind, object_id, short_link)} ({name}{where})")
    if len(ids) > 10:
        out.append(f"… {len(ids) - 10} more")
    return out
