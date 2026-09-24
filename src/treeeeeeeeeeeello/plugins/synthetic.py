"""Synthetic workspaces: rule-defined boards derived from ground truth.

A definition (TOML) selects cards with selector plugins (AND; `negate` to
exclude), scores them with a scorer plugin, and lays them out in lists. A
build runs those plugins (each run recorded with provenance and linked to the
build) and appends placements with a per-card `reason`. Builds are
regenerable; nothing in ground truth changes. See EXAMPLE for the format
(`treeeeeeeeeeeello synth example` prints it).
"""

from __future__ import annotations

import hashlib
import sqlite3
import tomllib
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from ..store import utcnow
from . import cards as card_rows
from . import runner
from .base import PluginError

GROUPS = ("list", "board", "label", "score_band", "none")
ORDERS = ("score", "original")

EXAMPLE = """\
description = "Infra work that is still alive, most urgent first"

[source]                          # scope (all optional)
boards = ["Product Roadmap"]      # any board ref form: name, shortLink, id, id suffix
# workspaces = ["my-workspace"]  # Trello workspace short names or ids
status = "open"                   # open | archived | all

[[select]]                        # zero or more selectors; a card must match all
plugin = "text"
any = ["postgres", "clickhouse", "deploy", "infra"]

[[select]]
plugin = "stale"
days = 180
negate = true                     # exclude what this selector selects

[score]                           # optional scorer
plugin = "priority.v1"
weights = { due = 3, activity = 1, progress = 1, discussion = 0.5 }

[layout]
group_by = "score_band"           # list | board | label | score_band | none
order_by = "score"                # score | original
limit = 40                        # optional cap after ordering
"""


@dataclass
class Definition:
    name: str
    description: str = ""
    source: dict[str, Any] = field(default_factory=dict)
    select: list[dict[str, Any]] = field(default_factory=list)
    score: dict[str, Any] | None = None
    group_by: str = "list"
    order_by: str = "score"
    limit: int | None = None


def parse(name: str, text: str) -> Definition:
    try:
        doc = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise PluginError(f"{name}: invalid TOML: {exc}") from None
    unknown = set(doc) - {"description", "source", "select", "score", "layout"}
    if unknown:
        raise PluginError(f"{name}: unknown top-level keys {sorted(unknown)}")
    layout = doc.get("layout", {})
    definition = Definition(
        name=name, description=doc.get("description", ""), source=doc.get("source", {}),
        select=doc.get("select", []), score=doc.get("score"),
        group_by=layout.get("group_by", "list"), order_by=layout.get("order_by", "score"),
        limit=layout.get("limit"),
    )
    if definition.group_by not in GROUPS:
        raise PluginError(f"{name}: group_by must be one of {GROUPS}")
    if definition.order_by not in ORDERS:
        raise PluginError(f"{name}: order_by must be one of {ORDERS}")
    if definition.group_by == "score_band" and not definition.score:
        raise PluginError(f"{name}: group_by = score_band needs a [score] section")
    for spec in [*definition.select, *([definition.score] if definition.score else [])]:
        plugin = runner.get(spec.get("plugin", ""))
        expected = "scorer" if spec is definition.score else "selector"
        if plugin.kind != expected:
            raise PluginError(f"{name}: {plugin.name} is a {plugin.kind}, expected a {expected}")
    return definition


def define(conn: sqlite3.Connection, name: str, text: str) -> int:
    """Validate and store a (new version of a) definition."""
    parse(name, text)
    digest = hashlib.sha256(text.encode()).hexdigest()
    latest = conn.execute(
        "SELECT id, toml_hash FROM synthetic_definitions WHERE name = ? ORDER BY id DESC LIMIT 1", (name,)
    ).fetchone()
    if latest and latest["toml_hash"] == digest:
        return int(latest["id"])
    cur = conn.execute(
        "INSERT INTO synthetic_definitions (name, toml, toml_hash, created_at) VALUES (?, ?, ?, ?)",
        (name, text, digest, utcnow()),
    )
    conn.commit()
    return int(cur.lastrowid or 0)


def definitions(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(
        "SELECT d.id, d.name, d.created_at, d.toml,"
        " (SELECT b.id FROM synthetic_builds b WHERE b.name = d.name ORDER BY b.id DESC LIMIT 1) AS build_id,"
        " (SELECT b.built_at FROM synthetic_builds b WHERE b.name = d.name ORDER BY b.id DESC LIMIT 1) AS built_at,"
        " (SELECT b.cards_placed FROM synthetic_builds b WHERE b.name = d.name ORDER BY b.id DESC LIMIT 1)"
        "   AS cards_placed"
        " FROM synthetic_definitions d"
        " WHERE d.id = (SELECT max(id) FROM synthetic_definitions WHERE name = d.name) ORDER BY d.name"
    )]


# Seeded once into a store with no synthetic workspaces, so the feature is
# visible from the start. They're ordinary definitions: edit or replace them.
STARTERS = {
    "Priority · all boards": """\
description = "Every open card, ranked by due pressure, recency, checklist progress and discussion"

[score]
plugin = "priority.v1"

[layout]
group_by = "score_band"
limit = 90
""",
    "Due & in progress": """\
description = "Cards with a due date or an unfinished checklist, most urgent first"

[[select]]
plugin = "has"
any = ["due", "open_checklist"]

[score]
plugin = "priority.v1"

[layout]
group_by = "board"
""",
    "With attachments": """\
description = "Cards carrying files (documents, code, images) across all boards"

[[select]]
plugin = "has"
any = ["attachments"]

[score]
plugin = "priority.v1"

[layout]
group_by = "board"
""",
    "Stale · 1 year+": """\
description = "Open cards untouched for a year or more: archive, revive, or recategorize"

[[select]]
plugin = "stale"
days = 365

[layout]
group_by = "board"
order_by = "original"
""",
}


def seed_starters(conn: sqlite3.Connection) -> list[str]:
    """Define STARTERS if the store has no synthetic workspaces yet."""
    if conn.execute("SELECT 1 FROM synthetic_definitions LIMIT 1").fetchone():
        return []
    for name, text in STARTERS.items():
        define(conn, name, text)
    return list(STARTERS)


def freshness(conn: sqlite3.Connection, name: str) -> dict[str, Any]:
    """Whether the latest build still reflects the current definition and inputs.
    Rebuilding is lazy: callers rebuild only when a board is opened and stale."""
    definition = conn.execute(
        "SELECT id FROM synthetic_definitions WHERE name = ? ORDER BY id DESC LIMIT 1", (name,)).fetchone()
    if definition is None:
        raise LookupError(f"no synthetic workspace {name!r}")
    build = latest_build(conn, name)
    seq, op = card_rows.input_snapshot(conn)
    if build is None:
        return {"stale": True, "why": "never built"}
    if build["definition_id"] != definition["id"]:
        return {"stale": True, "why": "definition changed"}
    if (build["input_seq"], build["input_op"]) != (seq, op):
        return {"stale": True, "why": "boards changed since the last build"}
    return {"stale": False, "why": "up to date"}


def ensure_built(conn: sqlite3.Connection, name: str) -> dict[str, Any]:
    """Rebuild if stale; returns the freshness verdict that applied."""
    verdict = freshness(conn, name)
    if verdict["stale"]:
        build(conn, name)
    return verdict


def _plugin_params(spec: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in spec.items() if k not in ("plugin", "negate")}


def build(conn: sqlite3.Connection, name: str, as_of: datetime | None = None) -> int:
    """Run the definition's plugins and append a new set of placements."""
    row = conn.execute(
        "SELECT id, toml FROM synthetic_definitions WHERE name = ? ORDER BY id DESC LIMIT 1", (name,)
    ).fetchone()
    if row is None:
        raise LookupError(f"no synthetic workspace {name!r}; define it first")
    definition = parse(name, row["toml"])
    as_of = as_of or datetime.now(UTC)
    src = definition.source
    scope_cards = card_rows.load(conn, boards=src.get("boards"), workspaces=src.get("workspaces"),
                                 status=src.get("status", "open"))
    seq, op = card_rows.input_snapshot(conn)
    cur = conn.execute(
        "INSERT INTO synthetic_builds (definition_id, name, built_at, input_seq, input_op, cards_in, cards_placed)"
        " VALUES (?, ?, ?, ?, ?, ?, 0)", (row["id"], name, utcnow(), seq, op, len(scope_cards)))
    build_id = int(cur.lastrowid or 0)
    conn.commit()
    scope = {"synthetic": name, "source": src}

    kept = {c["id"]: c for c in scope_cards}
    reasons: dict[str, list[str]] = defaultdict(list)
    for spec in definition.select:
        plugin = runner.get(spec["plugin"])
        _, results = runner.run(conn, plugin, _plugin_params(spec), list(kept.values()), scope, as_of, build_id)
        hit = {r.card_id: r.reason for r in results}
        if spec.get("negate"):
            kept = {cid: c for cid, c in kept.items() if cid not in hit}
        else:
            kept = {cid: c for cid, c in kept.items() if cid in hit}
            for cid in kept:
                reasons[cid].append(hit[cid])

    scores: dict[str, float] = {}
    if definition.score and kept:
        plugin = runner.get(definition.score["plugin"])
        _, results = runner.run(conn, plugin, _plugin_params(definition.score), list(kept.values()), scope,
                                as_of, build_id)
        for r in results:
            scores[r.card_id] = r.value
            reasons[r.card_id].append(r.reason)

    ordered = list(kept.values())
    if definition.order_by == "score" and scores:
        ordered.sort(key=lambda c: -scores.get(c["id"], 0.0))
    if definition.limit:
        ordered = ordered[: definition.limit]

    groups = _group(ordered, definition.group_by, scores)
    placements = [
        (build_id, list_name, list_pos, card["id"], pos, scores.get(card["id"]),
         "; ".join(reasons[card["id"]]) or "in scope")
        for list_pos, (list_name, members) in enumerate(groups)
        for pos, card in enumerate(members)
    ]
    conn.executemany(
        "INSERT INTO synthetic_placements (build_id, list_name, list_pos, card_id, pos, score, reason)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)", placements)
    conn.execute("UPDATE synthetic_builds SET cards_placed = ? WHERE id = ?", (len(placements), build_id))
    conn.commit()
    return build_id


def _group(ordered: list[dict[str, Any]], group_by: str, scores: dict[str, float]) -> list[tuple[str, list]]:
    if group_by == "none":
        return [("Cards", ordered)]
    if group_by == "score_band":
        values = sorted(scores.get(c["id"], 0.0) for c in ordered)
        if not values:
            return [("Cards", ordered)]
        hi, lo = values[int(len(values) * 2 / 3)], values[int(len(values) / 3)]
        bands: dict[str, list] = {"High": [], "Medium": [], "Low": []}
        for c in ordered:
            s = scores.get(c["id"], 0.0)
            bands["High" if s >= hi else "Medium" if s >= lo else "Low"].append(c)
        return [(k, v) for k, v in bands.items() if v]
    buckets: dict[str, list] = defaultdict(list)
    sort_key: dict[str, tuple] = {}
    for c in ordered:
        if group_by == "list":
            key = f"{c['board']} › {c['list']}"
            sort_key.setdefault(key, (c["board"], c["list_pos"] or 0))
        elif group_by == "board":
            key = c["board"]
            sort_key.setdefault(key, (key,))
        else:  # label
            key = c["labels"][0] if c["labels"] else "(no label)"
            sort_key.setdefault(key, (key == "(no label)", key.lower()))
        buckets[key].append(c)
    return sorted(buckets.items(), key=lambda kv: sort_key[kv[0]])


def latest_build(conn: sqlite3.Connection, name: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM synthetic_builds WHERE name = ? ORDER BY id DESC LIMIT 1", (name,)).fetchone()
    return dict(row) if row else None


def placements(conn: sqlite3.Connection, build_id: int) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(
        "SELECT p.list_name, p.list_pos, p.pos, p.card_id, p.score, p.reason, c.name, c.short_link AS ref,"
        " b.name AS board FROM synthetic_placements p LEFT JOIN eff_cards c ON c.id = p.card_id"
        " LEFT JOIN boards b ON b.id = c.board_id WHERE p.build_id = ? ORDER BY p.list_pos, p.pos",
        (build_id,))]
