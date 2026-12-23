"""Version history: what each recorded version of an object changed, and what
changed lately across the store.

Every sync and import appends to the `object_versions` ledger only what is new,
so a version always differs from the one before it: in content, or because the
object was deleted or came back. This module reads the ledger; it never writes.
The `history` and `changes` commands and the /history and /changes pages are
thin callers of it.
"""

from __future__ import annotations

import difflib
import json
import re
import sqlite3
from itertools import pairwise
from typing import Any

from . import normalize, query, refs

Record = dict[str, Any]

KINDS = normalize.KINDS
PAGE = 50
_MISSING = object()

# Bookkeeping that moves with every real edit: listed after the fields people edit.
_NOISY = {"dateLastActivity", "updated_at", "badges", "limits"}

# Fields holding the ids of other objects: Trello's `idList`, `idMembers`, …, and what
# imported (TIX) records call them.
_REFERENCE = re.compile(
    r"(id[A-Z]\w*|workspace|board|list|from_list|card|labels|people|person|author|members)"
)

# Text longer than this (or with line breaks) is shown as a line-by-line diff.
LONG_TEXT = 100
# Beyond these, a diff would cost more than it tells.
MAX_DIFF_CHARS = 400_000
MAX_WORD_DIFF_CHARS = 6_000
CONTEXT_LINES = 3

# Where an id mentioned by another object finds its name: table → name column.
_NAMED = {
    "lists": "name",
    "cards": "name",
    "boards": "name",
    "labels": "COALESCE(NULLIF(name, ''), color)",
    "members": "COALESCE(username, full_name)",
    "checklists": "name",
    "custom_fields": "name",
    "workspaces": "COALESCE(display_name, name)",
}


# ------------------------------------------------------------------ field diffs


def diff(before: Record, after: Record) -> list[Record]:
    """Field-by-field differences: [{field, label, change, before, after}], where
    change is added, removed or changed, and label is the field with the names of
    list items in place of their ids. Nested objects are compared key by key
    (`prefs.background`) and lists of objects by id (`checkItems[…].state`).
    What change detection ignores (see normalize.hashable) is ignored here too."""
    out: list[Record] = []
    _compare("", "", normalize.hashable(before), normalize.hashable(after), out)
    return sorted(
        out, key=lambda c: (re.split(r"[.\[ ]", c["field"])[0] in _NOISY, c["field"])
    )


def _compare(path: str, label: str, before: Any, after: Any, out: list[Record]) -> None:
    if before == after and type(before) is type(after):
        return
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(before.keys() | after.keys()):
            _compare(
                f"{path}.{key}" if path else key,
                f"{label}.{key}" if label else key,
                before.get(key, _MISSING),
                after.get(key, _MISSING),
                out,
            )
        return
    old, new = _by_id(before), _by_id(after)
    if old is not None and new is not None:
        for key in dict.fromkeys([*old, *new]):
            item = new.get(key) or old[key]
            _compare(
                f"{path}[{key}]",
                f"{label}[{item.get('name') or key}]",
                old.get(key, _MISSING),
                new.get(key, _MISSING),
                out,
            )
        kept_before = [k for k in old if k in new]
        kept_after = [k for k in new if k in old]
        if kept_before != kept_after:
            out.append(
                _change(f"{path} (order)", f"{label} (order)", kept_before, kept_after)
            )
        return
    out.append(_change(path, label, before, after))


def _by_id(value: Any) -> dict[str, Any] | None:
    """A list of objects keyed by their ids; None for anything else."""
    if not isinstance(value, list) or not all(
        isinstance(v, dict) and isinstance(v.get("id"), str) for v in value
    ):
        return None
    keyed = {v["id"]: v for v in value}
    return keyed if len(keyed) == len(value) else None


def _change(field: str, label: str, before: Any, after: Any) -> Record:
    return {
        "field": field,
        "label": label,
        "change": "added"
        if before is _MISSING
        else "removed"
        if after is _MISSING
        else "changed",
        "before": None if before is _MISSING else before,
        "after": None if after is _MISSING else after,
    }


def is_text(change: Record) -> bool:
    """Whether a change is best read as a line-by-line text diff."""
    values = [v for v in (change["before"], change["after"]) if v is not None]
    return (
        bool(values)
        and all(isinstance(v, str) for v in values)
        and any(len(v) > LONG_TEXT or "\n" in v for v in values)
    )


def text_diff(before: str | None, after: str | None) -> list[Record]:
    """A line diff to read: [{op, parts}], op being "-", "+", " " (context) or "…"
    (unchanged lines left out). `parts` is [(text, differs)]; a line rewritten in
    place marks just the words that differ."""
    before, after = before or "", after or ""
    if len(before) + len(after) > MAX_DIFF_CHARS:
        note = f"too long to compare here ({len(before)} → {len(after)} characters)"
        return [{"op": "…", "parts": [(note, False)]}]
    a, b = before.splitlines(), after.splitlines()
    out: list[Record] = []
    matcher = difflib.SequenceMatcher(None, a, b)
    position = 0
    for group in matcher.get_grouped_opcodes(CONTEXT_LINES):
        if skipped := group[0][1] - position:
            out.append(_skipped(skipped))
        for tag, a1, a2, b1, b2 in group:
            position = a2
            if tag == "equal":
                out += [{"op": " ", "parts": [(line, False)]} for line in a[a1:a2]]
                continue
            old, new = a[a1:a2], b[b1:b2]
            pairs = [_word_diff(x, y) for x, y in zip(old, new, strict=False)]
            out += [
                {"op": "-", "parts": pairs[i][0] if i < len(pairs) else [(line, False)]}
                for i, line in enumerate(old)
            ]
            out += [
                {"op": "+", "parts": pairs[i][1] if i < len(pairs) else [(line, False)]}
                for i, line in enumerate(new)
            ]
    if not out and before != after:
        return [{"op": "…", "parts": [("only line endings differ", False)]}]
    if out and len(a) > position:
        out.append(_skipped(len(a) - position))
    return out


def _skipped(count: int) -> Record:
    text = f"{count} unchanged line{'s' if count != 1 else ''}"
    return {"op": "…", "parts": [(text, False)]}


def _word_diff(before: str, after: str) -> tuple[list, list]:
    if len(before) + len(after) > MAX_WORD_DIFF_CHARS:
        return [(before, False)], [(after, False)]
    a, b = re.findall(r"\s+|\w+|[^\w\s]", before), re.findall(r"\s+|\w+|[^\w\s]", after)
    matcher = difflib.SequenceMatcher(None, a, b, autojunk=False)
    if matcher.ratio() < 0.4:  # rewritten: marking nearly every word only adds noise
        return [(before, False)], [(after, False)]
    old: list[tuple[str, bool]] = []
    new: list[tuple[str, bool]] = []
    for tag, a1, a2, b1, b2 in matcher.get_opcodes():
        if a2 > a1:
            old.append(("".join(a[a1:a2]), tag != "equal"))
        if b2 > b1:
            new.append(("".join(b[b1:b2]), tag != "equal"))
    return old, new


def _add_names(conn: sqlite3.Connection, changes: list[Record]) -> None:
    """Give changes that mention other objects (see _REFERENCE) a `names` map
    from those ids to what they are called now."""

    def ids(change: Record) -> set[str]:
        key = re.split(r"[.\]]", change["field"])[-1]
        if not _REFERENCE.fullmatch(key):
            return set()
        found: set[str] = set()
        for value in (change["before"], change["after"]):
            values = value if isinstance(value, list) else [value]
            found |= {v for v in values if isinstance(v, str)}
        return found

    mentioned = {id(c): ids(c) for c in changes}
    wanted = sorted(set().union(*mentioned.values()))
    names: dict[str, str] = {}
    for start in range(0, len(wanted), 500):
        part = wanted[start : start + 500]
        marks = ", ".join("?" for _ in part)
        for table, column in _NAMED.items():
            names |= {
                r[0]: r[1]
                for r in conn.execute(
                    f"SELECT id, {column} FROM {table} WHERE id IN ({marks})", part
                )
                if r[1]
            }
    for change in changes:
        if known := {i: names[i] for i in mentioned[id(change)] if i in names}:
            change["names"] = known


# --------------------------------------------------------------------- versions

_VERSION = (
    "SELECT v.seq, v.kind, v.id, v.board_id, v.sync_run_id, v.observed_at, v.deleted, v.raw,"
    " r.workspace, r.mode FROM object_versions v LEFT JOIN sync_runs r ON r.id = v.sync_run_id"
)


def title(conn: sqlite3.Connection, kind: str, raw: Record) -> str:
    """What to call an object, from its own recorded JSON (so deleted ones have a name
    too). An action is called by its type and what it was about."""
    if kind == "action":
        data = raw.get("data") or {}
        about = (data.get("card") or data.get("list") or data.get("board") or {}).get(
            "name"
        )
        if about is None and isinstance(raw.get("card"), str):  # an imported one
            row = conn.execute(
                "SELECT name FROM cards WHERE id = ?", (raw["card"],)
            ).fetchone()
            about = row and row[0]
        return " · ".join(str(p) for p in (raw.get("type") or "action", about) if p)
    for key in ("displayName", "fullName", "name", "username", "color"):
        if raw.get(key):
            return str(raw[key])
    return str(raw.get("id") or "(unnamed)")


def run_name(workspace: str | None, mode: str | None) -> str:
    if workspace is None:
        return "unknown run"
    if workspace.startswith("import:"):
        return f"import of {workspace.removeprefix('import:')}"
    return f"{mode} sync of {workspace}"


def _event(row: sqlite3.Row, previous: sqlite3.Row | None) -> str:
    if row["deleted"]:
        return "deleted"
    if previous is None:
        return "created"
    return "reappeared" if previous["deleted"] else "changed"


def _entry(
    conn: sqlite3.Connection, row: sqlite3.Row, previous: sqlite3.Row | None
) -> Record:
    """One version against the one before it."""
    raw = json.loads(row["raw"])
    return {
        "seq": row["seq"],
        "kind": row["kind"],
        "id": row["id"],
        "title": title(conn, row["kind"], raw),
        "board_id": row["board_id"],
        "event": _event(row, previous),
        "observed_at": row["observed_at"],
        "run_id": row["sync_run_id"],
        "run": run_name(row["workspace"], row["mode"]),
        "previous": previous["seq"] if previous else None,
        "changes": diff(json.loads(previous["raw"]) if previous else {}, raw),
    }


def resolve(conn: sqlite3.Connection, kind: str, ref: str) -> str:
    """The id behind any ref form. Refs only find what still exists, so an exact
    id in the ledger counts too: deleted objects have a history to read."""
    if kind not in refs.ENTITIES:
        return ref
    try:
        return refs.resolve_one(conn, kind, ref)
    except LookupError:
        if conn.execute(
            "SELECT 1 FROM object_versions WHERE kind = ? AND id = ? LIMIT 1",
            (kind, ref),
        ).fetchone():
            return ref
        raise


def versions(
    conn: sqlite3.Connection,
    kind: str,
    object_id: str,
    before: int | None = None,
    limit: int = PAGE,
) -> Record:
    """One object's versions, newest first, each with its changes from the one
    before: {"versions": […], "next": pass as `before` for the next page, or None}."""
    rows = conn.execute(
        f"{_VERSION} WHERE v.kind = ? AND v.id = ?"
        + (" AND v.seq < ?" if before is not None else "")
        + " ORDER BY v.seq DESC LIMIT ?",
        [kind, object_id, *([] if before is None else [before]), limit + 1],
    ).fetchall()
    if not rows and before is None:
        raise LookupError(f"no recorded versions of {kind} {object_id!r}")
    entries = [_entry(conn, row, prev) for row, prev in pairwise([*rows, None]) if row]
    entries = entries[:limit]
    _add_names(conn, [c for e in entries for c in e["changes"]])
    return {
        "versions": entries,
        "next": entries[-1]["seq"] if len(rows) > limit else None,
    }


def version_list(conn: sqlite3.Connection, kind: str, object_id: str) -> list[Record]:
    """Just seq, time and deleted for every version, newest first (to choose two from)."""
    return query.rows(
        conn,
        "SELECT seq, observed_at, deleted FROM object_versions"
        " WHERE kind = ? AND id = ? ORDER BY seq DESC",
        (kind, object_id),
    )


def _load(
    conn: sqlite3.Connection, seq: int, kind: str | None, object_id: str | None
) -> sqlite3.Row:
    row = conn.execute(f"{_VERSION} WHERE v.seq = ?", (seq,)).fetchone()
    if row is None or (
        kind is not None and (row["kind"], row["id"]) != (kind, object_id)
    ):
        of = f" of {kind} {object_id}" if kind else ""
        raise LookupError(f"no version #{seq}{of}")
    return row


def raw(
    conn: sqlite3.Connection,
    seq: int,
    kind: str | None = None,
    object_id: str | None = None,
) -> Record:
    """The JSON recorded as version `seq` (of this object, when one is named)."""
    return json.loads(_load(conn, seq, kind, object_id)["raw"])


def compare(
    conn: sqlite3.Connection, kind: str, object_id: str, a: int, b: int | None = None
) -> Record:
    """Changes from one version to another, older to newer whichever is given
    first: {"from", "to", "changes"}. With only `a`: from the version before it."""
    if b is None:
        row = conn.execute(
            "SELECT max(seq) FROM object_versions WHERE kind = ? AND id = ? AND seq < ?",
            (kind, object_id, a),
        ).fetchone()
        old = _load(conn, row[0], kind, object_id) if row[0] is not None else None
        new = _load(conn, a, kind, object_id)
    else:
        old, new = (_load(conn, seq, kind, object_id) for seq in sorted((a, b)))
    changes = diff(json.loads(old["raw"]) if old else {}, json.loads(new["raw"]))
    _add_names(conn, changes)

    def side(row: sqlite3.Row | None) -> Record | None:
        return row and {
            "seq": row["seq"],
            "observed_at": row["observed_at"],
            "deleted": bool(row["deleted"]),
        }

    return {"from": side(old), "to": side(new), "changes": changes}


# ----------------------------------------------------------------- what changed


def recent(
    conn: sqlite3.Connection,
    kind: str | None = None,
    board_id: str | None = None,
    run_id: int | None = None,
    before: int | None = None,
    limit: int = PAGE,
) -> Record:
    """Recent versions across the store, newest first, optionally of one kind,
    board or run. Same shape as `versions`, plus each entry's board name."""
    # Which index to walk is spelled out: the planner has no statistics here and
    # would sort full rows, or walk the whole table for a rare kind. Each choice
    # reads index entries (or rows in seq order) and only `limit` whole versions.
    if run_id is not None:
        source = "object_versions NOT INDEXED"
    elif board_id is not None:
        source = "object_versions INDEXED BY object_versions_board"
    elif kind is not None:
        source = "object_versions INDEXED BY object_versions_obj"
    else:
        source = "object_versions"
    filters = {
        "sync_run_id = ?": run_id,
        "board_id = ?": board_id,
        "kind = ?": kind,
        "seq < ?": before,
    }
    where = [clause for clause, value in filters.items() if value is not None]
    seqs = [
        r[0]
        for r in conn.execute(
            f"SELECT seq FROM {source}"
            + (f" WHERE {' AND '.join(where)}" if where else "")
            + " ORDER BY seq DESC LIMIT ?",
            [*(v for v in filters.values() if v is not None), limit + 1],
        )
    ]
    page = seqs[:limit]
    previous = {
        seq: row
        for seq in page
        if (
            row := conn.execute(
                "SELECT p.seq, p.deleted, p.raw FROM object_versions v JOIN object_versions p"
                " ON p.kind = v.kind AND p.id = v.id AND p.seq < v.seq"
                " WHERE v.seq = ? ORDER BY p.seq DESC LIMIT 1",
                (seq,),
            ).fetchone()
        )
    }
    entries = [
        _entry(conn, _load(conn, seq, None, None), previous.get(seq)) for seq in page
    ]
    boards = dict(conn.execute("SELECT id, name FROM boards").fetchall())
    for entry in entries:
        entry["board"] = boards.get(entry["board_id"])
    return {"versions": entries, "next": page[-1] if len(seqs) > limit else None}


def run_summary(conn: sqlite3.Connection, run_id: int) -> Record:
    """One sync or import run, with how many versions of each kind it recorded."""
    rows = query.rows(conn, "SELECT * FROM sync_runs WHERE id = ?", (run_id,))
    if not rows:
        raise LookupError(f"no sync run #{run_id}")
    return {
        **rows[0],
        "name": run_name(rows[0]["workspace"], rows[0]["mode"]),
        "kinds": query.rows(
            conn,
            "SELECT kind, count(*) AS versions, sum(deleted) AS deleted"
            " FROM object_versions WHERE sync_run_id = ? GROUP BY kind ORDER BY kind",
            (run_id,),
        ),
    }
