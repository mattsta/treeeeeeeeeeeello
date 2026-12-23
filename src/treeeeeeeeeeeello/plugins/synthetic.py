"""Synthetic workspaces: rule-defined boards derived from ground truth.

A definition (TOML) selects cards with selector plugins (AND; `negate` to
exclude), scores them with a scorer plugin, and lays them out in lists. A
build runs those plugins (each run recorded with provenance and linked to the
build) and appends placements with a per-card `reason`. Builds are
regenerable; nothing in ground truth changes. See EXAMPLE for the format
(`treeeeeeeeeeeello synth example` prints it).
"""

from __future__ import annotations

import difflib
import hashlib
import re
import sqlite3
import tomllib
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from ..chat import ChatSettings
from ..embedding.profiles import EmbeddingProfile
from ..store import utcnow
from . import cards as card_rows
from . import pins, runner, subdocs, topics
from .base import PluginError
from .vectors import ALL_TEMPLATES, Embedder
from .vectors import matrix as vectors_matrix

GROUPS = (
    "list",
    "board",
    "label",
    "score_band",
    "category",
    "cluster",
    "fixed",
    "none",
)
ORDERS = ("score", "original")

EXAMPLE = """\
description = "Infra work that is still alive, most urgent first"

[source]                          # scope (all optional)
boards = ["Product Roadmap"]      # any board ref form: name, shortLink, id, id suffix
# workspaces = ["my-workspace"]  # Trello workspace short names or ids
status = "open"                   # open | archived | closed-board | all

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
group_by = "score_band"           # list | board | label | score_band | cluster | none
order_by = "score"                # score | original
limit = 40                        # optional cap after ordering

# group_by = "cluster" groups cards by topic. Defaults chosen by `cluster sweep`
# measurements (docs/ARCHITECTURE.md, "Choosing clustering settings"):
# template = "U-mean/md512c"      # card vectors: content only (default), U-mean (with board › list), U-head, T0–T5
# cluster_method = "hdbscan"      # hdbscan (outliers kept apart) | kmeans (clusters = k)
# cluster_reducer = "umap"        # umap | pca, before hdbscan
# cluster_dims = 16               # components after reduction (0: full space)
# min_cluster_size = 15           # smallest group you would call a topic
# min_samples = 1                 # lower = fewer cards left unclustered; 0 = library default
# cluster_selection = "eom"       # eom | leaf (many small, homogeneous)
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
    clusters: int = 8  # k, for cluster_method = "kmeans"
    cluster_method: str = (
        "hdbscan"  # hdbscan (outliers kept apart) | kmeans (every card assigned)
    )
    min_cluster_size: int = 15  # hdbscan: smallest group you would call a topic
    cluster_selection: str = (
        "eom"  # hdbscan: eom (most persistent) | leaf (many small, homogeneous)
    )
    min_samples: int | None = (
        1  # hdbscan; 0 in TOML = library default (= min_cluster_size); lower = less noise
    )
    cluster_reducer: str = "umap"  # before hdbscan: umap | pca
    cluster_dims: int = 16  # components after reduction (0: full space)
    cluster_epsilon: float = (
        0.0  # hdbscan cluster_selection_epsilon: merge clusters closer than this
    )
    reassign_outliers: float | None = (
        None  # opt-in: min cosine to move an outlier into its nearest topic
    )
    template: str = (
        subdocs.CLUSTER_TEMPLATE
    )  # clustering vectors: content only (not board/list), nothing skipped
    profile: str | None = (
        None  # embedding profile for cluster layouts (default: [embedding] default)
    )
    groups: list[dict[str, Any]] = field(
        default_factory=list
    )  # group_by = "fixed": [{name, cards: [ids]}]
    snapshot: dict[str, Any] | None = (
        None  # provenance of a frozen readout (e.g. explorer parameters)
    )
    explore: str | None = (
        None  # the explorer view this board was saved from (a /explore?… URL)
    )


def parse(name: str, text: str) -> Definition:
    try:
        doc = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise PluginError(f"{name}: invalid TOML: {exc}") from None
    unknown = set(doc) - {
        "description",
        "source",
        "select",
        "score",
        "classify",
        "layout",
        "snapshot",
        "retired",
    }
    if unknown:
        raise PluginError(f"{name}: unknown top-level keys {sorted(unknown)}")
    layout = doc.get("layout", {})
    definition = Definition(
        name=name,
        description=doc.get("description", ""),
        source=doc.get("source", {}),
        select=doc.get("select", []),
        score=doc.get("score"),
        classify=doc.get("classify"),
        group_by=layout.get("group_by", "list"),
        order_by=layout.get("order_by", "score"),
        limit=layout.get("limit"),
        clusters=layout.get("clusters", 8),
        cluster_method=layout.get("cluster_method", "hdbscan"),
        min_cluster_size=layout.get("min_cluster_size", 15),
        cluster_selection=layout.get("cluster_selection", "eom"),
        reassign_outliers=layout.get("reassign_outliers"),
        min_samples=layout.get("min_samples", 1) or None,
        cluster_reducer=layout.get("cluster_reducer", "umap"),
        cluster_dims=layout.get("cluster_dims", 16),
        cluster_epsilon=float(layout.get("cluster_epsilon", 0.0)),
        profile=layout.get("profile"),
        explore=layout.get("explore") or (doc.get("snapshot") or {}).get("explore"),
        groups=list(layout.get("groups", [])),
        snapshot=doc.get("snapshot"),
        template=layout.get("template", subdocs.CLUSTER_TEMPLATE),
    )
    if not isinstance(doc.get("retired", False), bool):
        raise PluginError(f"{name}: retired must be true or false")
    if definition.group_by not in GROUPS:
        raise PluginError(f"{name}: group_by must be one of {GROUPS}")
    if definition.order_by not in ORDERS:
        raise PluginError(f"{name}: order_by must be one of {ORDERS}")
    if definition.group_by == "score_band" and not definition.score:
        raise PluginError(f"{name}: group_by = score_band needs a [score] section")
    if definition.group_by == "category" and not definition.classify:
        raise PluginError(
            f'{name}: group_by = category needs a [classify] section (e.g. plugin = "llm.categorize")'
        )
    if definition.group_by == "fixed" and not all(
        isinstance(g, dict) and g.get("name") and isinstance(g.get("cards"), list)
        for g in definition.groups or [None]
    ):
        raise PluginError(
            f"{name}: group_by = fixed needs [[layout.groups]] entries with a name and a cards list"
        )
    if definition.template not in ALL_TEMPLATES:
        raise PluginError(
            f"{name}: layout.template must be one of {sorted(ALL_TEMPLATES)}"
        )
    if definition.cluster_method not in ("hdbscan", "kmeans"):
        raise PluginError(f"{name}: layout.cluster_method must be hdbscan or kmeans")
    if definition.cluster_reducer not in topics.REDUCERS:
        raise PluginError(
            f"{name}: layout.cluster_reducer must be one of {topics.REDUCERS}"
        )
    if definition.cluster_selection not in ("eom", "leaf"):
        raise PluginError(f"{name}: layout.cluster_selection must be eom or leaf")
    if not 2 <= definition.clusters <= 30:
        raise PluginError(f"{name}: layout.clusters must be between 2 and 30")
    sections = [(s, "selector") for s in definition.select]
    sections += [(definition.score, "scorer")] if definition.score else []
    sections += [(definition.classify, "classifier")] if definition.classify else []
    for spec, expected in sections:
        plugin = runner.get(spec.get("plugin", ""))
        if plugin.kind != expected:
            raise PluginError(
                f"{name}: {plugin.name} is a {plugin.kind}, expected a {expected}"
            )
    return definition


def define(conn: sqlite3.Connection, name: str, text: str) -> int:
    """Validate and store a (new version of a) definition."""
    if "/" in name or not name.strip():
        raise PluginError(
            f"board names can't be empty or contain \"/\" (it would break the board's URL): {name!r}"
        )
    parse(name, text)
    digest = hashlib.sha256(text.encode()).hexdigest()
    latest = conn.execute(
        "SELECT id, toml_hash FROM synthetic_definitions WHERE name = ? ORDER BY id DESC LIMIT 1",
        (name,),
    ).fetchone()
    if latest and latest["toml_hash"] == digest:
        return int(latest["id"])
    cur = conn.execute(
        "INSERT INTO synthetic_definitions (name, toml, toml_hash, created_at) VALUES (?, ?, ?, ?)",
        (name, text, digest, utcnow()),
    )
    conn.commit()
    return int(cur.lastrowid or 0)


class UnknownBoard(LookupError):
    pass


class Conflict(PluginError):
    """The definition got a newer version after the one being edited."""


def latest(conn: sqlite3.Connection, name: str) -> dict[str, Any]:
    """The current definition of a board (id, toml, created_at), retired or not."""
    row = conn.execute(
        "SELECT id, toml, created_at FROM synthetic_definitions WHERE name = ?"
        " ORDER BY id DESC LIMIT 1",
        (name,),
    ).fetchone()
    if row is None:
        raise UnknownBoard(f"no synthetic workspace {name!r}")
    return dict(row)


def definition(
    conn: sqlite3.Connection, name: str, version: int | None = None
) -> dict[str, Any]:
    """One version of a board's definition (default: the current one)."""
    if version is None:
        return latest(conn, name)
    row = conn.execute(
        "SELECT id, toml, created_at FROM synthetic_definitions WHERE id = ? AND name = ?",
        (version, name),
    ).fetchone()
    if row is None:
        raise LookupError(f"no version {version} of {name!r}")
    return dict(row)


def save_edit(conn: sqlite3.Connection, name: str, text: str, base: int | None) -> int:
    """`define`, unless someone saved another version since `base` (the version the
    editor was opened on; None: a new board)."""
    try:
        newest = latest(conn, name)
    except UnknownBoard:
        newest = None
    if newest and base is None:
        raise Conflict(f"there is already a board {name!r} (version {newest['id']})")
    if newest and newest["id"] != base:
        raise Conflict(
            f"version {newest['id']} was saved while you were editing version {base}"
        )
    return define(conn, name, text)


def is_retired(text: str) -> bool:
    try:
        return tomllib.loads(text).get("retired") is True
    except tomllib.TOMLDecodeError:
        return False


def with_retired(text: str, retired: bool) -> str:
    """The definition with `retired = true` at the top, or without it; the rest is
    kept as written."""
    lines = text.splitlines(keepends=True)
    table = next(
        (i for i, line in enumerate(lines) if line.lstrip().startswith("[")), len(lines)
    )
    kept = [
        line
        for i, line in enumerate(lines)
        if i >= table or not re.match(r"\s*retired\s*=", line)
    ]
    out = ("retired = true\n" if retired else "") + "".join(kept)
    before, after = tomllib.loads(text), tomllib.loads(out)
    before.pop("retired", None)
    if (after.pop("retired", False), after) != (retired, before):
        raise PluginError(
            "could not change only `retired` in this definition; edit it by hand"
        )
    return out


def retire(conn: sqlite3.Connection, name: str, retired: bool = True) -> bool:
    """Hide a board from every list (or bring it back). It is a new version of the
    definition, so nothing is lost. Returns whether anything changed."""
    text = latest(conn, name)["toml"]
    if is_retired(text) == retired:
        return False
    define(conn, name, with_retired(text, retired))
    return True


def span(
    conn: sqlite3.Connection, name: str, old: int | None = None, new: int | None = None
) -> tuple[int, int]:
    """The two versions to compare. `new` defaults to the current one, `old` to the one
    before `new` (or `new` itself when it is the first)."""
    ids = [
        r[0]
        for r in conn.execute(
            "SELECT id FROM synthetic_definitions WHERE name = ? ORDER BY id", (name,)
        )
    ]
    if not ids:
        raise UnknownBoard(f"no synthetic workspace {name!r}")
    for wanted in (old, new):
        if wanted is not None and wanted not in ids:
            raise LookupError(f"no version {wanted} of {name!r}")
    new = ids[-1] if new is None else new
    return ids[max(ids.index(new) - 1, 0)] if old is None else old, new


def diff(
    conn: sqlite3.Connection, name: str, old: int | None = None, new: int | None = None
) -> str:
    """Unified diff between two versions (see `span`); empty: the same text."""
    old, new = span(conn, name, old, new)
    return "\n".join(
        difflib.unified_diff(
            definition(conn, name, old)["toml"].splitlines(),
            definition(conn, name, new)["toml"].splitlines(),
            f"version {old}",
            f"version {new}",
            lineterm="",
        )
    )


def definitions(
    conn: sqlite3.Connection, retired: bool = False
) -> list[dict[str, Any]]:
    """The current definition of every board in use (or, instead, of every retired one)."""
    return [
        dict(r)
        for r in conn.execute(
            "SELECT d.id, d.name, d.created_at, d.toml,"
            " (SELECT b.id FROM synthetic_builds b WHERE b.name = d.name ORDER BY b.id DESC LIMIT 1) AS build_id,"
            " (SELECT b.built_at FROM synthetic_builds b WHERE b.name = d.name ORDER BY b.id DESC LIMIT 1) AS built_at,"
            " (SELECT b.cards_placed FROM synthetic_builds b WHERE b.name = d.name ORDER BY b.id DESC LIMIT 1)"
            "   AS cards_placed"
            " FROM synthetic_definitions d"
            " WHERE d.id = (SELECT max(id) FROM synthetic_definitions WHERE name = d.name) ORDER BY d.name"
        )
        if is_retired(r["toml"]) == retired
    ]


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
    definition = latest(conn, name)
    if is_retired(definition["toml"]):
        return {"stale": False, "why": "retired: kept as it was last built"}
    build = latest_build(conn, name)
    seq, op = card_rows.input_snapshot(conn)
    if build is None:
        return {"stale": True, "why": "never built"}
    if build["definition_id"] != definition["id"]:
        return {"stale": True, "why": "definition changed"}
    if (build["input_seq"], build["input_op"]) != (seq, op):
        return {"stale": True, "why": "boards changed since the last build"}
    return {"stale": False, "why": "up to date"}


def ensure_built(
    conn: sqlite3.Connection, name: str, **build_options: Any
) -> dict[str, Any]:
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
    profiles: dict[str, EmbeddingProfile] | None = None,
    progress: Callable[..., None] = lambda *_: None,
    chat: ChatSettings | None = None,
) -> int:
    """Run the definition's plugins and append a new set of placements.
    `embedding` is the audited profile for embedding plugins and cluster layouts."""
    row = conn.execute(
        "SELECT id, toml FROM synthetic_definitions WHERE name = ? ORDER BY id DESC LIMIT 1",
        (name,),
    ).fetchone()
    if row is None:
        raise LookupError(f"no synthetic workspace {name!r}; define it first")
    if is_retired(row["toml"]):
        raise PluginError(f"{name!r} is retired; bring it back to build it")
    definition = parse(name, row["toml"])
    if (
        definition.profile
    ):  # the layout names its embedding model (e.g. saved from the explorer)
        if not profiles or definition.profile not in profiles:
            raise PluginError(
                f"{name}: layout.profile {definition.profile!r} is not a configured embedding profile"
            )
        embedding = profiles[definition.profile]
    run_options = {"embedding": embedding, "progress": progress, "chat": chat}
    as_of = as_of or datetime.now(UTC)
    src = definition.source
    scope_cards = card_rows.load(
        conn,
        boards=src.get("boards"),
        workspaces=src.get("workspaces"),
        status=src.get("status", "open"),
    )
    seq, op = card_rows.input_snapshot(conn)
    cur = conn.execute(
        "INSERT INTO synthetic_builds (definition_id, name, built_at, input_seq, input_op, cards_in, cards_placed)"
        " VALUES (?, ?, ?, ?, ?, ?, 0)",
        (row["id"], name, utcnow(), seq, op, len(scope_cards)),
    )
    build_id = int(cur.lastrowid or 0)
    conn.commit()
    scope = {"synthetic": name, "source": src}

    kept = {c["id"]: c for c in scope_cards}
    reasons: dict[str, list[str]] = defaultdict(list)
    for spec in definition.select:
        plugin = runner.get(spec["plugin"])
        _, results = runner.run(
            conn,
            plugin,
            _plugin_params(spec),
            list(kept.values()),
            scope,
            as_of,
            build_id,
            **run_options,
        )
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
        _, results = runner.run(
            conn,
            plugin,
            _plugin_params(definition.score),
            list(kept.values()),
            scope,
            as_of,
            build_id,
            **run_options,
        )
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
        _, results = runner.run(
            conn,
            plugin,
            _plugin_params(definition.classify),
            ordered,
            scope,
            as_of,
            build_id,
            **run_options,
        )
        for r in results:
            labels[r.card_id] = (r.detail or {}).get("label", "(unclassified)")
            reasons[r.card_id].append(r.reason)

    clusters: dict[str, str] = {}
    if definition.group_by == "cluster" and ordered:
        if embedding is None:
            raise PluginError(
                f"{name}: group_by = cluster needs an embedding profile ([embedding] in the config)"
            )
        embedder = Embedder(
            embedding,
            conn,
            run_id=None,
            progress=progress,
            label=f"synthetic {name!r} build {build_id} cluster",
        )
        clusters, reassigned = cluster_names(conn, embedder, ordered, definition)
        for cid, cluster in clusters.items():
            note = (
                f" (outlier; joined at similarity {reassigned[cid]:.2f})"
                if cid in reassigned
                else ""
            )
            reasons[cid].append(f"cluster: {cluster}{note}")

    if definition.group_by == "fixed":
        # A frozen readout (e.g. an explorer snapshot): cards stay in the groups recorded,
        # in the recorded order; cards that appeared since are shown apart, never guessed.
        rank: dict[str, int] = {}
        for g in definition.groups:
            for i, cid in enumerate(g["cards"]):
                clusters.setdefault(cid, g["name"])
                rank.setdefault(cid, i)
        ordered.sort(key=lambda c: rank.get(c["id"], len(rank)))
        for c in ordered:
            clusters.setdefault(c["id"], "(new since snapshot)")
            reasons[c["id"]].append(f"snapshot group: {clusters[c['id']]}")

    groups = _group(
        ordered,
        "cluster" if definition.group_by == "fixed" else definition.group_by,
        scores,
        labels,
        clusters,
    )
    placements = [
        (
            build_id,
            list_name,
            list_pos,
            card["id"],
            pos,
            scores.get(card["id"]),
            "; ".join(reasons[card["id"]]) or "in scope",
        )
        for list_pos, (list_name, members) in enumerate(groups)
        for pos, card in enumerate(members)
    ]
    conn.executemany(
        "INSERT INTO synthetic_placements (build_id, list_name, list_pos, card_id, pos, score, reason)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        placements,
    )
    conn.execute(
        "UPDATE synthetic_builds SET cards_placed = ? WHERE id = ?",
        (len(placements), build_id),
    )
    conn.commit()
    return build_id


def _group(
    ordered: list[dict[str, Any]],
    group_by: str,
    scores: dict[str, float],
    labels: dict[str, str] | None = None,
    clusters: dict[str, str] | None = None,
) -> list[tuple[str, list]]:
    if group_by in ("category", "cluster"):
        assigned = labels if group_by == "category" else clusters
        buckets_by: dict[str, list] = defaultdict(list)
        for c in ordered:
            buckets_by[(assigned or {}).get(c["id"], "(unassigned)")].append(c)
        # biggest groups first; unassigned/other last
        return sorted(
            buckets_by.items(),
            key=lambda kv: (kv[0].startswith("("), -len(kv[1]), kv[0].lower()),
        )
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


def cluster_names(
    conn: sqlite3.Connection,
    embedder: Embedder,
    cards: list[dict[str, Any]],
    definition: Definition,
) -> tuple[dict[str, str], dict[str, float]]:
    """Topic per card: embeddings made with the model's clustering prompt (its document
    prompt when it publishes none) → plugins.topics (PCA + HDBSCAN, c-TF-IDF names)."""
    ids = embedder.embed_cards(cards, definition.template, "clustering")
    keys, data = vectors_matrix(conn, ids)
    texts = {c["id"]: topics.naming_text(c) for c in cards}
    result = topics.cluster(
        keys,
        data,
        texts,
        method=definition.cluster_method,
        min_cluster_size=definition.min_cluster_size,
        k=definition.clusters,
        selection=definition.cluster_selection,
        reassign_outliers=definition.reassign_outliers,
        min_samples=definition.min_samples,
        reducer=definition.cluster_reducer,
        epsilon=definition.cluster_epsilon,
        dims=definition.cluster_dims,
    )
    return result.labels, result.reassigned


def latest_build(conn: sqlite3.Connection, name: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM synthetic_builds WHERE name = ? ORDER BY id DESC LIMIT 1",
        (name,),
    ).fetchone()
    return dict(row) if row else None


def placements(conn: sqlite3.Connection, build_id: int) -> list[dict[str, Any]]:
    """Where each card of a build is shown: the rules' placements with pins on top."""
    rows = [
        dict(r)
        for r in conn.execute(
            "SELECT p.list_name, p.list_pos, p.pos, p.card_id, p.score, p.reason, c.name, c.short_link AS ref,"
            " b.name AS board FROM synthetic_placements p LEFT JOIN eff_cards c ON c.id = p.card_id"
            " LEFT JOIN boards b ON b.id = c.board_id WHERE p.build_id = ? ORDER BY p.list_pos, p.pos",
            (build_id,),
        )
    ]
    name, toml = conn.execute(
        "SELECT b.name, d.toml FROM synthetic_builds b JOIN synthetic_definitions d"
        " ON d.id = b.definition_id WHERE b.id = ?",
        (build_id,),
    ).fetchone()
    return pins.overlay(rows, pins.active(conn, name) if can_pin(toml) else {})


def can_pin(toml: str) -> bool:
    """Pins suit boards whose rules choose the column. A snapshot's topics are
    curated instead, and a board with one column has nowhere to move a card."""
    layout = tomllib.loads(toml).get("layout", {})
    return layout.get("group_by", "list") not in ("fixed", "none")


def column_names(toml: str, placed: list[dict[str, Any]]) -> list[str]:
    """The board's columns in order: the rules' own (even if pins emptied one), then
    categories without cards, then columns only pins use. Pinning never moves a column."""
    doc = tomllib.loads(toml)
    wanted: list[str] = []
    if doc.get("layout", {}).get("group_by") == "category":
        wanted = [str(c) for c in doc.get("classify", {}).get("categories", [])]
    ruled = {p["rules_pos"]: p["pinned_from"] or p["list_name"] for p in placed}
    names = pins.column_order([ruled[i] for i in sorted(ruled)], wanted)
    return pins.column_order(names, [p["list_name"] for p in placed])


def pin(
    conn: sqlite3.Connection, name: str, card_id: str, to: str | None, actor: str
) -> str | None:
    """Pin a card to column `to`, or take its pin off (None, or the column the rules
    chose). Returns the column it is pinned to now."""
    if to is None and unpin(conn, name, [card_id], actor):
        return None  # any pin can be taken off, even one the board can't show
    build = latest_build(conn, name)
    if build is None:
        raise pins.PinError(f"{name!r} has not been built yet")
    toml = conn.execute(
        "SELECT toml FROM synthetic_definitions WHERE id = ?", (build["definition_id"],)
    ).fetchone()[0]
    if not can_pin(toml):
        raise pins.PinError(f"cards on {name!r} can't be pinned to a column")
    placed = placements(conn, build["id"])
    row = next((p for p in placed if p["card_id"] == card_id), None)
    if row is None:
        raise pins.PinError(f"card {card_id} is not on {name!r}")
    ruled = row["pinned_from"] or row["list_name"]
    if to is not None and to not in [*column_names(toml, placed), ruled]:
        raise pins.PinError(f"{name!r} has no column {to!r}")
    if to == ruled:
        to = None
    if to != (row["list_name"] if row["pinned_from"] else None):
        pins.record(conn, name, card_id, to, actor)
    return to


def unpin(
    conn: sqlite3.Connection, name: str, card_ids: list[str] | None, actor: str
) -> list[str]:
    """Take the pins of these cards off (None: every pin of the board). Returns the
    cards that had one."""
    active = pins.active(conn, name)
    chosen = [c for c in (active if card_ids is None else card_ids) if c in active]
    for card_id in chosen:
        pins.record(conn, name, card_id, None, actor)
    return chosen


def pinned(conn: sqlite3.Connection, name: str) -> list[dict[str, Any]]:
    """Every pin of a board, newest first: the column it asks for, the one the rules
    chose, who pinned it and when. `shown` is False for a pin that has no effect now,
    and `note` says why (or that only the pin keeps its column alive)."""
    latest(conn, name)  # an unknown board is an error, not an empty list
    build = latest_build(conn, name)
    ruled: dict[str, str] = {}
    toml = ""
    if build:
        ruled = dict(
            conn.execute(
                "SELECT card_id, list_name FROM synthetic_placements WHERE build_id = ?",
                (build["id"],),
            ).fetchall()
        )
        toml = conn.execute(
            "SELECT toml FROM synthetic_definitions WHERE id = ?",
            (build["definition_id"],),
        ).fetchone()[0]
    columns = set(ruled.values()) | set(
        map(str, tomllib.loads(toml).get("classify", {}).get("categories", []))
    )
    out = []
    for card_id, p in pins.active(conn, name).items():
        card = conn.execute(
            "SELECT short_link, name, board_id FROM eff_cards WHERE id = ?", (card_id,)
        ).fetchone()
        shown, note = True, ""
        if build is None:
            shown, note = False, "the board has not been built yet"
        elif not can_pin(toml):
            shown, note = False, "this board's layout has no columns to pin to"
        elif card is None:
            shown, note = False, "the card no longer exists"
        elif card_id not in ruled:
            shown, note = False, "the rules no longer select this card"
        elif p["list_name"] not in columns:
            note = "the rules no longer make this column; the pin keeps it"
        out.append(
            {
                "card_id": card_id,
                "ref": (card and card["short_link"]) or card_id,
                "card": card["name"] if card else None,
                "board_id": card["board_id"] if card else None,
                "column": p["list_name"],
                "rules_column": ruled.get(card_id),
                "actor": p["actor"],
                "at": p["at"],
                "shown": shown,
                "note": note,
                "id": p["id"],
            }
        )
    return sorted(out, key=lambda p: -p["id"])
