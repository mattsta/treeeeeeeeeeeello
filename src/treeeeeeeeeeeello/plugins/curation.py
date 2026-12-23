"""Curating snapshot boards: rename, merge and split topics, move cards between them.

A snapshot board is a synthetic definition with `group_by = "fixed"` and a list
of [[layout.groups]] (name + ordered card ids). Each curation step stores a new
version of that definition (synthetic_definitions is append-only), so every step
is recorded and any earlier version can be restored. The history is derived by
comparing consecutive versions; nothing else needs recording.
"""

from __future__ import annotations

import difflib
import json
import sqlite3
import tomllib
from collections.abc import Callable
from typing import Any

from ..embedding.profiles import EmbeddingProfile
from . import synthetic
from .base import PluginError
from .cards import load_by_ids
from .vectors import Embedder

Group = dict[str, Any]  # {"name": str, "cards": [card ids]}
NEW_SINCE = "(new since snapshot)"


class CurationError(PluginError):
    pass


def _toml_str(value: str) -> str:
    return json.dumps(
        value, ensure_ascii=False
    )  # a JSON string is a valid TOML basic string


def groups_of(text: str) -> list[Group]:
    doc = tomllib.loads(text)
    layout = doc.get("layout", {})
    if layout.get("group_by") != "fixed":
        raise CurationError('only snapshot boards (group_by = "fixed") can be curated')
    return [
        {"name": g["name"], "cards": list(g["cards"])} for g in layout.get("groups", [])
    ]


def with_groups(text: str, groups: list[Group]) -> str:
    """The definition text with its [[layout.groups]] tables replaced (everything
    else, comments included, kept as written). Empty groups are dropped."""
    kept, skipping = [], False
    for line in text.splitlines():
        header = line.strip()
        if header == "[[layout.groups]]":
            skipping = True
            continue
        if skipping and header.startswith("["):
            skipping = False
        if not skipping:
            kept.append(line)
    while kept and not kept[-1].strip():
        kept.pop()
    out = kept[:]
    for g in groups:
        if g["cards"]:
            out += [
                "",
                "[[layout.groups]]",
                f"name = {_toml_str(g['name'])}",
                "cards = [" + ", ".join(_toml_str(c) for c in g["cards"]) + "]",
            ]
    return "\n".join(out) + "\n"


def _valid_name(name: str, groups: list[Group], allow: str | None = None) -> str:
    name = name.strip()
    if not name:
        raise CurationError("a topic needs a name")
    if name.startswith("("):
        raise CurationError(
            'names starting with "(" are reserved for cards outside any topic'
        )
    if any(g["name"] == name and g["name"] != allow for g in groups):
        raise CurationError(f"there is already a topic {name!r}; merge into it instead")
    return name


def _find(groups: list[Group], name: str) -> Group:
    for g in groups:
        if g["name"] == name:
            return g
    raise CurationError(f"no topic {name!r} on this board")


def rename(groups: list[Group], old: str, new: str) -> list[Group]:
    _find(groups, old)["name"] = _valid_name(new, groups, allow=old)
    return groups


def merge(groups: list[Group], source: str, into: str) -> list[Group]:
    if source == into:
        raise CurationError("a topic cannot be merged into itself")
    src, dst = _find(groups, source), _find(groups, into)
    dst["cards"] += [c for c in src["cards"] if c not in dst["cards"]]
    groups.remove(src)
    return groups


def move(
    groups: list[Group], card: str, to: str, index: int | None = None
) -> list[Group]:
    """Put `card` into topic `to` (created if new: that is how a topic is split)
    at `index` (default: the end). A card outside every topic can be moved in."""
    for g in groups:
        if card in g["cards"]:
            g["cards"].remove(card)
    if to == NEW_SINCE:
        return [g for g in groups if g["cards"]]  # back out of every topic
    try:
        target = _find(groups, to)
    except CurationError:
        target = {"name": _valid_name(to, groups), "cards": []}
        groups.append(target)
    position = (
        len(target["cards"])
        if index is None
        else max(0, min(index, len(target["cards"])))
    )
    target["cards"].insert(position, card)
    return [g for g in groups if g["cards"]]


def split(groups: list[Group], cards: list[str], new: str) -> list[Group]:
    new = _valid_name(new, groups)
    for card in cards:
        groups = move(groups, card, new)
    return groups


def apply(conn: sqlite3.Connection, board: str, op: str, **args: Any) -> int:
    """Apply one curation step to a snapshot board; returns the new definition id."""
    current = _latest(conn, board)
    groups = groups_of(current["toml"])
    match op:
        case "rename":
            groups = rename(groups, args["group"], args["name"])
        case "merge":
            groups = merge(groups, args["group"], args["into"])
        case "move":
            if args.get("existing") and args["to"] != NEW_SINCE:
                _find(
                    groups, args["to"]
                )  # a new topic is made by `split`, not by a typo
            index = args.get("index")
            groups = move(
                groups,
                args["card"],
                args["to"],
                int(index) if index not in (None, "") else None,
            )
        case "split":
            groups = split(groups, list(args["cards"]), args["name"])
        case _:
            raise CurationError(f"unknown curation step {op!r}")
    return synthetic.define(conn, board, with_groups(current["toml"], groups))


def restore(conn: sqlite3.Connection, board: str, definition_id: int) -> int:
    row = conn.execute(
        "SELECT toml FROM synthetic_definitions WHERE id = ? AND name = ?",
        (definition_id, board),
    ).fetchone()
    if row is None:
        raise CurationError(f"no version {definition_id} of {board!r}")
    # Going back to old rules or topics never retires a board or brings one back.
    retired = synthetic.is_retired(_latest(conn, board)["toml"])
    return synthetic.define(conn, board, synthetic.with_retired(row["toml"], retired))


def _latest(conn: sqlite3.Connection, board: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT id, toml FROM synthetic_definitions WHERE name = ? ORDER BY id DESC LIMIT 1",
        (board,),
    ).fetchone()
    if row is None:
        raise CurationError(f"no synthetic board {board!r}")
    return row


def compare(conn: sqlite3.Connection, board: str) -> dict[str, Any]:
    """The snapshot against the cards as they are now, per topic:
    - still here / gone (archived, deleted, or out of the board's scope),
    - active since the snapshot (moved, edited, commented…),
    - new cards (in scope, in no topic) with the topic they are nearest to: a
      suggestion from stored vectors (cosine to each topic's centroid), never a
      placement until someone moves the card.
    Cards without a stored vector are listed as such (embed them, then compare)."""
    import numpy as np

    from .vectors import matrix as vectors_matrix

    current = _latest(conn, board)
    definition = synthetic.parse(board, current["toml"])
    groups = groups_of(current["toml"])
    snap = definition.snapshot or {}
    taken = str(snap.get("taken_at") or "")
    build = synthetic.latest_build(conn, board)
    in_scope = (
        {p["card_id"]: p for p in synthetic.placements(conn, build["id"])}
        if build
        else {}
    )
    grouped = {c for g in groups for c in g["cards"]}
    new_ids = [c for c in in_scope if c not in grouped]
    every = list(grouped | set(new_ids))
    info = (
        {
            r["id"]: dict(r)
            for r in conn.execute(
                f"SELECT e.id, e.name, e.closed, e.date_last_activity, e.board_id, e.short_link AS ref, b.name AS board, l.name AS list"
                f" FROM eff_cards e JOIN boards b ON b.id = e.board_id LEFT JOIN lists l ON l.id = e.list_id"
                f" WHERE e.id IN ({','.join('?' * len(every))})",
                every,
            )
        }
        if every
        else {}
    )

    profile = snap.get("profile") or definition.profile
    template = snap.get("template") or definition.template
    ids = {
        r["item_key"]: r["id"]
        for r in conn.execute(
            "SELECT id, item_key FROM embeddings WHERE profile = ? AND template = ? AND purpose = 'clustering'",
            (profile, template),
        )
        if r["item_key"] in info
    }
    keys, data = vectors_matrix(conn, ids)
    unit = (
        data / np.maximum(np.linalg.norm(data, axis=1, keepdims=True), 1e-12)
        if len(keys)
        else data
    )
    row_of = {k: i for i, k in enumerate(keys)}

    topics, centroids = [], []
    for g in groups:
        here = [c for c in g["cards"] if c in in_scope]
        gone = [c for c in g["cards"] if c not in in_scope]
        active = [
            c
            for c in here
            if taken and (info.get(c, {}).get("date_last_activity") or "") > taken
        ]
        rows = [row_of[c] for c in g["cards"] if c in row_of]
        centroid = unit[rows].mean(axis=0) if rows else None
        if centroid is not None:
            centroid = centroid / max(float(np.linalg.norm(centroid)), 1e-12)
        centroids.append(centroid)
        topics.append(
            {
                "name": g["name"],
                "cards": len(g["cards"]),
                "here": len(here),
                "gone": gone,
                "active": active,
                "joining": [],
            }
        )

    new = []
    for c in sorted(
        new_ids,
        key=lambda c: info.get(c, {}).get("date_last_activity") or "",
        reverse=True,
    ):
        entry = {
            "id": c,
            **{
                k: info.get(c, {}).get(k)
                for k in (
                    "ref",
                    "name",
                    "board",
                    "list",
                    "board_id",
                    "date_last_activity",
                )
            },
        }
        if c in row_of and any(x is not None for x in centroids):
            sims = [
                (float(unit[row_of[c]] @ x), i)
                for i, x in enumerate(centroids)
                if x is not None
            ]
            sims.sort(reverse=True)
            entry["suggest"] = [
                {"topic": topics[i]["name"], "similarity": round(s, 3)}
                for s, i in sims[:3]
            ]
            topics[sims[0][1]]["joining"].append(c)
        else:
            entry["suggest"] = []
        new.append(entry)
    return {
        "board": board,
        "taken_at": taken,
        "profile": profile,
        "template": template,
        "topics": topics,
        "new": new,
        "without_vector": [n["id"] for n in new if not n["suggest"]],
        "names": {k: v.get("name") for k, v in info.items()},
        "built_at": build["built_at"] if build else None,
    }


def describe_change(
    before: list[Group], after: list[Group], names: dict[str, str] | None = None
) -> list[str]:
    """What changed between two versions of a board's topics, in words."""
    names = names or {}
    b = {g["name"]: g["cards"] for g in before}
    a = {g["name"]: g["cards"] for g in after}
    where_b = {c: g for g, cards in b.items() for c in cards}
    where_a = {c: g for g, cards in a.items() for c in cards}
    out = []
    gone, new = [n for n in b if n not in a], [n for n in a if n not in b]
    for old in list(gone):  # same cards under a new name: a rename
        match = next((n for n in new if set(a[n]) == set(b[old])), None)
        if match:
            out.append(f"renamed “{old}” to “{match}”")
            gone.remove(old)
            new.remove(match)
            for c in b[old]:
                where_b[c] = match
    for old in gone:
        took = {where_a.get(c) for c in b[old]} - {None}
        if len(took) == 1 and (into := took.pop()) in b:
            out.append(f"merged “{old}” into “{into}”")
            for c in b[old]:
                where_b[c] = into
    moved = [
        (c, where_b.get(c), where_a.get(c))
        for c in set(where_b) | set(where_a)
        if where_b.get(c) != where_a.get(c)
    ]
    for n in new:
        out.append(f"new topic “{n}” ({len(a[n])} cards)")
    for card, src, dst in sorted(moved, key=lambda m: (m[2] or "", m[0])):
        if dst in new and src is not None:
            continue  # covered by "new topic"
        label = names.get(card, card)
        out.append(f"moved “{label}” from “{src or NEW_SINCE}” to “{dst or NEW_SINCE}”")
    if not out and [g["cards"] for g in before] != [g["cards"] for g in after]:
        out.append("reordered cards")
    return out


def history(conn: sqlite3.Connection, board: str) -> list[dict[str, Any]]:
    """Every version of a board, newest first, with what each one changed: topics in
    words, rules as a count of lines (`synthetic.diff` shows them), retiring."""
    rows = conn.execute(
        "SELECT id, created_at, toml FROM synthetic_definitions WHERE name = ? ORDER BY id",
        (board,),
    ).fetchall()
    ids = set()
    versions = []
    for r in rows:
        try:
            groups = groups_of(r["toml"])
        except CurationError, tomllib.TOMLDecodeError:
            groups = None
        versions.append((r, groups))
        ids |= {c for g in groups or [] for c in g["cards"]}
    names = (
        dict(
            conn.execute(
                f"SELECT id, name FROM cards WHERE id IN ({','.join('?' * len(ids))})",
                list(ids),
            ).fetchall()
        )
        if ids
        else {}
    )
    out: list[dict[str, Any]] = []
    previous: list[Group] | None = None  # the topics before this version
    rules: str | None = None  # everything but the topics, before this version
    retired = False
    for r, groups in versions:
        changes = []
        if synthetic.is_retired(r["toml"]) != retired:
            retired = not retired
            changes.append("retired" if retired else "brought back")
        if groups is not None:
            if previous is None:
                changes.append(
                    f"snapshot taken: {len(groups)} topics, {sum(len(g['cards']) for g in groups)} cards"
                )
            else:
                changes += describe_change(previous, groups, names)
        now = _rules(r["toml"])
        if rules is None:
            if groups is None:
                changes.append("defined")
        elif now != rules:
            changes.append(_lines_changed(rules, now))
        out.append(
            {
                "id": r["id"],
                "at": r["created_at"],
                "changes": changes or ["no change to topics or rules"],
            }
        )
        previous = groups if groups is not None else previous
        rules = now
    return list(reversed(out))


def _rules(text: str) -> str:
    """A definition without its topics and `retired` line: what "rules edited" is about."""
    try:
        return with_groups(synthetic.with_retired(text, False), [])
    except PluginError, tomllib.TOMLDecodeError:
        return text


def _lines_changed(old: str, new: str) -> str:
    steps = [
        line[0] for line in difflib.ndiff(old.splitlines(), new.splitlines()) if line
    ]
    return f"rules edited: {steps.count('+')} lines added, {steps.count('-')} removed"


def embed_missing(
    conn: sqlite3.Connection,
    board: str,
    profiles: dict[str, EmbeddingProfile],
    progress: Callable[..., None] = lambda *_: None,
) -> int:
    """Compute the vectors `compare` lacks for new cards (this may start the profile's
    embedding server); returns how many cards have one now."""
    result = compare(conn, board)
    profile = profiles.get(result["profile"])
    if profile is None:
        raise CurationError(
            f"{result['profile']!r}, the embedding profile of {board!r}, is not configured"
        )
    if not result["without_vector"]:
        return 0
    ids = Embedder(
        profile, conn, label=f"compare {board}", progress=progress
    ).embed_cards(
        load_by_ids(conn, result["without_vector"]),
        result["template"],
        "clustering",
        skip_over_length=True,
    )
    return len(ids)


def topics(conn: sqlite3.Connection, board: str) -> list[dict[str, Any]]:
    """The topics of a snapshot board, each with its cards (id, ref, name) in order."""
    groups = groups_of(_latest(conn, board)["toml"])
    ids = [c for g in groups for c in g["cards"]]
    known = {
        r["id"]: (r["short_link"] or r["id"], r["name"])
        for r in conn.execute(
            f"SELECT id, short_link, name FROM eff_cards WHERE id IN ({','.join('?' * len(ids))})",
            ids,
        )
    }
    return [
        {
            "name": g["name"],
            "cards": [
                {"id": c, "ref": ref, "name": name}
                for c in g["cards"]
                for ref, name in [known.get(c, (c, "(card no longer present)"))]
            ],
        }
        for g in groups
    ]
