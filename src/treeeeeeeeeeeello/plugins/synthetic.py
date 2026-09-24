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
import re
import sqlite3
import tomllib
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import numpy as np

from ..embedding.profiles import EmbeddingProfile
from ..store import utcnow
from . import cards as card_rows
from . import runner
from .base import PluginError
from .vectors import DEFAULT_TEMPLATE, TEMPLATES, Embedder
from .vectors import matrix as vectors_matrix

GROUPS = ("list", "board", "label", "score_band", "category", "cluster", "none")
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
    classify: dict[str, Any] | None = None
    group_by: str = "list"
    order_by: str = "score"
    limit: int | None = None
    clusters: int = 6
    template: str = DEFAULT_TEMPLATE  # card text composition used for cluster embeddings


def parse(name: str, text: str) -> Definition:
    try:
        doc = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise PluginError(f"{name}: invalid TOML: {exc}") from None
    unknown = set(doc) - {"description", "source", "select", "score", "classify", "layout"}
    if unknown:
        raise PluginError(f"{name}: unknown top-level keys {sorted(unknown)}")
    layout = doc.get("layout", {})
    definition = Definition(
        name=name, description=doc.get("description", ""), source=doc.get("source", {}),
        select=doc.get("select", []), score=doc.get("score"), classify=doc.get("classify"),
        group_by=layout.get("group_by", "list"), order_by=layout.get("order_by", "score"),
        limit=layout.get("limit"), clusters=layout.get("clusters", 6),
        template=layout.get("template", DEFAULT_TEMPLATE),
    )
    if definition.group_by not in GROUPS:
        raise PluginError(f"{name}: group_by must be one of {GROUPS}")
    if definition.order_by not in ORDERS:
        raise PluginError(f"{name}: order_by must be one of {ORDERS}")
    if definition.group_by == "score_band" and not definition.score:
        raise PluginError(f"{name}: group_by = score_band needs a [score] section")
    if definition.group_by == "category" and not definition.classify:
        raise PluginError(f"{name}: group_by = category needs a [classify] section (e.g. plugin = \"llm.categorize\")")
    if definition.template not in TEMPLATES:
        raise PluginError(f"{name}: layout.template must be one of {sorted(TEMPLATES)}")
    if not 2 <= definition.clusters <= 30:
        raise PluginError(f"{name}: layout.clusters must be between 2 and 30")
    sections = [(s, "selector") for s in definition.select]
    sections += [(definition.score, "scorer")] if definition.score else []
    sections += [(definition.classify, "classifier")] if definition.classify else []
    for spec, expected in sections:
        plugin = runner.get(spec.get("plugin", ""))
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


def ensure_built(conn: sqlite3.Connection, name: str, **build_options: Any) -> dict[str, Any]:
    """Rebuild if stale; returns the freshness verdict that applied."""
    verdict = freshness(conn, name)
    if verdict["stale"]:
        build(conn, name, **build_options)
    return verdict


def _plugin_params(spec: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in spec.items() if k not in ("plugin", "negate")}


def build(
    conn: sqlite3.Connection,
    name: str,
    as_of: datetime | None = None,
    embedding: EmbeddingProfile | None = None,
    progress: Callable[[str], None] = lambda _msg: None,
) -> int:
    """Run the definition's plugins and append a new set of placements.
    `embedding` is the audited profile for embedding plugins and cluster layouts."""
    run_options = {"embedding": embedding, "progress": progress}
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
        _, results = runner.run(conn, plugin, _plugin_params(spec), list(kept.values()), scope, as_of, build_id,
                                **run_options)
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
                                as_of, build_id, **run_options)
        for r in results:
            scores[r.card_id] = r.value
            reasons[r.card_id].append(r.reason)

    ordered = list(kept.values())
    if definition.order_by == "score" and scores:
        ordered.sort(key=lambda c: -scores.get(c["id"], 0.0))
    if definition.limit:
        ordered = ordered[: definition.limit]

    # Classify after limiting: model calls are spent only on cards that are shown.
    labels: dict[str, str] = {}
    if definition.classify and ordered:
        plugin = runner.get(definition.classify["plugin"])
        _, results = runner.run(conn, plugin, _plugin_params(definition.classify), ordered, scope, as_of, build_id,
                                **run_options)
        for r in results:
            labels[r.card_id] = (r.detail or {}).get("label", "(unclassified)")
            reasons[r.card_id].append(r.reason)

    clusters: dict[str, str] = {}
    if definition.group_by == "cluster" and ordered:
        if embedding is None:
            raise PluginError(f"{name}: group_by = cluster needs an embedding profile ([embedding] in the config)")
        embedder = Embedder(embedding, conn, run_id=None, progress=progress)
        clusters = cluster_names(conn, embedder, ordered, definition.clusters, definition.template)
        for cid, cluster in clusters.items():
            reasons[cid].append(f"cluster: {cluster}")

    groups = _group(ordered, definition.group_by, scores, labels, clusters)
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


def _group(ordered: list[dict[str, Any]], group_by: str, scores: dict[str, float],
           labels: dict[str, str] | None = None, clusters: dict[str, str] | None = None) -> list[tuple[str, list]]:
    if group_by in ("category", "cluster"):
        assigned = labels if group_by == "category" else clusters
        buckets_by: dict[str, list] = defaultdict(list)
        for c in ordered:
            buckets_by[(assigned or {}).get(c["id"], "(unassigned)")].append(c)
        # biggest groups first; unassigned/other last
        return sorted(buckets_by.items(), key=lambda kv: (kv[0].startswith("("), -len(kv[1]), kv[0].lower()))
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


STOPWORDS = set("""a an and are as at be by for from has have in into is it its of on or that the this to
use using was we when which with you your not no do does can will what how why vs via""".split())


def cluster_names(conn: sqlite3.Connection, embedder: Embedder, cards: list[dict[str, Any]], k: int,
                  template: str = DEFAULT_TEMPLATE) -> dict[str, str]:
    """k-means (cosine, deterministic farthest-point init) over card embeddings made with the
    model's clustering prompt (its document prompt when it publishes none).
    Each cluster is named by its most distinctive title words."""
    ids = embedder.embed_cards(cards, template, "clustering")
    order, data = vectors_matrix(conn, ids)
    if not order:
        return {}
    k = max(1, min(k, len(order)))
    unit = data / np.maximum(np.linalg.norm(data, axis=1, keepdims=True), 1e-12)
    # Farthest-point initialisation: deterministic, spreads the starting centers.
    centers = [0]
    closest = 1 - unit @ unit[0]
    while len(centers) < k:
        centers.append(int(np.argmax(closest)))
        closest = np.minimum(closest, 1 - unit @ unit[centers[-1]])
    center_vecs = unit[centers].copy()
    assignment = np.full(len(order), -1)
    for _ in range(50):
        new = np.argmax(unit @ center_vecs.T, axis=1)
        if np.array_equal(new, assignment):
            break
        assignment = new
        for j in range(k):
            members = unit[assignment == j]
            if len(members):
                mean = members.sum(axis=0)
                center_vecs[j] = mean / max(float(np.linalg.norm(mean)), 1e-12)
    titles = {c["id"]: c["name"] or "" for c in cards}
    overall = _word_counts(titles.values())
    names = {}
    for j in range(k):
        counts = _word_counts(titles[order[i]] for i in np.flatnonzero(assignment == j))
        top = sorted(counts, key=lambda w: (-(counts[w] / (overall[w] ** 0.5)), w))[:3]
        names[j] = f"{j + 1} · {' / '.join(top) or 'misc'}"
    return {cid: names[int(assignment[i])] for i, cid in enumerate(order)}




def _word_counts(texts: Iterable[str]) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    for text in texts:
        for word in set(re.findall(r"[a-z][a-z0-9+#.-]{2,}", text.lower())):
            if word not in STOPWORDS:
                counts[word] += 1
    return counts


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
