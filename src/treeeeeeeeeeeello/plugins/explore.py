"""Cluster explorer data: 2-D maps of card embeddings, clusters, model comparison.

Uses the same clustering as synthetic topic boards (plugins.topics), so what
you explore is what the boards produce. The 2-D map is only a view: PCA
(linear, fast, faithful to global distances) or t-SNE (non-linear, keeps local
neighbourhoods, distorts global distances — cluster positions and gaps on a
t-SNE map are not meaningful). Clusters are always computed in the model's
own space, never on the 2-D map.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import Counter
from collections.abc import Callable
from functools import lru_cache
from typing import Any
from urllib.parse import urlencode

import numpy as np
from sklearn.decomposition import PCA
from sklearn.manifold import TSNE
from sklearn.metrics import adjusted_rand_score

from .. import markdown
from ..embedding.profiles import EmbeddingProfile
from ..store import utcnow
from . import cards as card_rows
from . import subdocs, synthetic, topics
from .vectors import Embedder
from .vectors import matrix as vectors_matrix

PROJECTIONS = ("pca", "tsne")
POINTS = (
    "cards",
    "subdocs",
)  # one point per card, or per sub-document (linked to its card)
# topics.cluster keywords; min_samples None = the library default (= min_cluster_size)
CLUSTER_DEFAULTS: dict[str, Any] = {
    "method": "hdbscan",
    "min_cluster_size": 15,
    "min_samples": 1,
    "selection": "eom",
    "epsilon": 0.0,
    "dims": 16,
    "reducer": "umap",
    "k": 8,
}


def scope_cards(
    conn: sqlite3.Connection, boards: list[str] | None
) -> list[dict[str, Any]]:
    return card_rows.load(conn, boards=boards or None, status="open")


def scope_units(
    conn: sqlite3.Connection,
    profile: EmbeddingProfile,
    cards: list[dict[str, Any]],
    can_embed: bool,
    progress: Callable[..., None] = lambda *_: None,
) -> tuple[list[str], np.ndarray, dict[str, subdocs.SubDoc]]:
    """Clustering-purpose sub-document vectors (default chunker) for the cards,
    with each sub-document. Read-only: only what is already stored."""
    progress(
        f"{profile.name}: loading sub-document vectors for {len(cards)} cards (embedding any that are new)"
    )
    if can_embed:
        ids, subs_by_card = subdocs.embed_units(
            Embedder(profile, conn, label="explore", progress=progress),
            cards,
            subdocs.CLUSTER_CHUNKER,
            "clustering",
        )
    else:
        wanted = {c["id"] for c in cards}
        subs_by_card = {}
        for r in conn.execute(
            "SELECT * FROM units WHERE profile = ? AND chunker = ? ORDER BY card_id, kind,"
            " source_id, idx",
            (profile.name, subdocs.CLUSTER_CHUNKER),
        ):
            if r["card_id"] in wanted:
                subs_by_card.setdefault(r["card_id"], []).append(
                    subdocs.SubDoc(
                        r["unit_key"],
                        r["card_id"],
                        r["kind"],
                        r["source_id"],
                        r["idx"],
                        r["of_n"],
                        r["char_start"],
                        r["char_end"],
                        r["header"],
                        r["text"],
                        r["tokens"],
                    )
                )
        known = {s.key for subs in subs_by_card.values() for s in subs}
        ids = {
            r["item_key"]: r["id"]
            for r in conn.execute(
                "SELECT id, item_key FROM embeddings WHERE profile = ? AND template = ? AND purpose = 'clustering'",
                (profile.name, subdocs.unit_template(subdocs.CLUSTER_CHUNKER)),
            )
            if r["item_key"] in known
        }
    keys, data = vectors_matrix(conn, ids)
    by_key = {s.key: s for subs in subs_by_card.values() for s in subs}
    return keys, data, {key: by_key[key] for key in keys}


def scope_vectors(
    conn: sqlite3.Connection,
    profile: EmbeddingProfile,
    cards: list[dict[str, Any]],
    template: str,
    can_embed: bool,
    progress: Callable[..., None] = lambda *_: None,
) -> tuple[list[str], np.ndarray, int]:
    """Clustering-purpose vectors for the cards (embedding missing ones only if allowed)."""
    progress(
        f"{profile.name} {template}: loading vectors for {len(cards)} cards (embedding any that are new)"
    )
    if can_embed:
        ids = Embedder(profile, conn, label="explore", progress=progress).embed_cards(
            cards, template, "clustering", skip_over_length=True
        )
    else:
        wanted = {c["id"] for c in cards}
        ids = {
            r["item_key"]: r["id"]
            for r in conn.execute(
                "SELECT id, item_key FROM embeddings WHERE profile = ? AND template = ? AND purpose = 'clustering'",
                (profile.name, template),
            )
            if r["item_key"] in wanted
        }
    keys, data = vectors_matrix(conn, ids)
    return keys, data, len(cards) - len(keys)


@lru_cache(maxsize=32)
def _project(
    digest: str, data_bytes: bytes, shape: tuple[int, int], method: str
) -> np.ndarray:
    data = np.frombuffer(data_bytes, dtype=np.float32).reshape(shape).astype(np.float64)
    unit = data / np.maximum(np.linalg.norm(data, axis=1, keepdims=True), 1e-12)
    if method == "tsne":
        perplexity = max(5.0, min(30.0, (shape[0] - 1) / 3))
        return TSNE(
            n_components=2,
            metric="cosine",
            init="pca",
            perplexity=perplexity,
            random_state=42,
        ).fit_transform(unit)
    return PCA(n_components=2, random_state=42).fit_transform(unit)


def settings(**given: Any) -> dict[str, Any]:
    """Clustering settings (topics.cluster keywords), defaults filled in; unknown keys rejected."""
    unknown = set(given) - set(CLUSTER_DEFAULTS)
    if unknown:
        raise ValueError(
            f"unknown clustering settings {sorted(unknown)}; use {sorted(CLUSTER_DEFAULTS)}"
        )
    return {
        **CLUSTER_DEFAULTS,
        **{k: v for k, v in given.items() if v is not None or k == "min_samples"},
    }


def describe(cluster: dict[str, Any]) -> str:
    """Clustering settings in words, for progress lines."""
    if cluster["method"] == "kmeans":
        return f"k-means k={cluster['k']}"
    reduce = (
        f"{cluster['reducer'].upper()} {cluster['dims']}"
        if cluster["dims"]
        else "full space"
    )
    samples = "= min" if cluster["min_samples"] is None else cluster["min_samples"]
    return (
        f"{reduce} → HDBSCAN {cluster['selection']}, min size {cluster['min_cluster_size']},"
        f" min samples {samples}"
    )


def explore(
    conn: sqlite3.Connection,
    profile: EmbeddingProfile,
    template: str = "T3",
    boards: list[str] | None = None,
    projection: str = "pca",
    can_embed: bool = True,
    points: str = "cards",
    progress: Callable[..., None] = lambda *_: None,
    **cluster: Any,
) -> dict[str, Any]:
    cluster = settings(**cluster)
    if projection not in PROJECTIONS:
        raise ValueError(f"projection must be one of {PROJECTIONS}")
    if points not in POINTS:
        raise ValueError(f"points must be one of {POINTS}")
    cards = scope_cards(conn, boards)
    by_id = {c["id"]: c for c in cards}
    units: dict[str, subdocs.SubDoc] = {}
    if points == "subdocs":
        keys, data, units = scope_units(conn, profile, cards, can_embed, progress)
        missing = len(cards) - len({u.card_id for u in units.values()})
        # Name topics from each chunk's own text, not the "board › list › title" context line it carries.
        texts = {
            key: (by_id[units[key].card_id]["name"] or "")
            if units[key].kind == "head"
            else subdocs.matched_view(units[key])["text"]
            for key in keys
        }
    else:
        keys, data, missing = scope_vectors(
            conn, profile, cards, template, can_embed, progress
        )
        # Name topics from what the vectors saw of each card: its title and description
        # (not only the title), without URLs; the explanation below shows the terms.
        texts = {cid: topics.naming_text(by_id[cid]) for cid in keys}
    if len(keys) < 3:
        return {
            "points": [],
            "clusters": [],
            "missing": missing,
            "cards": len(cards),
            "can_embed": can_embed,
            "params": {"profile": profile.name, "template": template, "points": points},
        }
    what = "sub-documents" if points == "subdocs" else "cards"
    progress(f"clustering {len(keys)} {what}: {describe(cluster)}")
    result = topics.cluster(keys, data, texts, **cluster)
    progress(
        f"{result.topics} clusters, {result.outliers} unclustered; drawing the map ({projection})"
    )
    digest = hashlib.sha256(data.tobytes()).hexdigest()
    xy = _project(digest, data.astype(np.float32).tobytes(), data.shape, projection)
    points_: list[dict[str, Any]] = []
    for key, (x, y) in zip(keys, xy):
        unit = units.get(key)
        card = by_id[unit.card_id if unit else key]
        point = {
            "id": card["id"],
            "x": round(float(x), 4),
            "y": round(float(y), 4),
            "cluster": result.labels[key],
            "name": card["name"],
            "board": card["board"],
            "list": card["list"],
            "board_id": card["board_id"],
            "list_id": card["list_id"],
            "workspace": card["workspace"],
            "workspace_id": card["workspace_id"],
            "ref": card.get("short_link"),
            "similarity": None,
            "snippet": markdown.unescape_trello(card.get("description") or "").strip()[
                :180
            ],
        }
        if unit:
            view = subdocs.matched_view(unit)
            point.update(
                {
                    "unit": key,
                    "kind": unit.kind,
                    "chunk": f"{unit.index + 1}/{unit.of}",
                    "excerpt": view["text"][:240],
                }
            )
        points_.append(point)
    explained = explain(keys, data, result.labels, points_, result.terms)
    clusters = sorted(
        (
            {"name": n, "outliers": n == topics.OUTLIERS, **e}
            for n, e in explained.items()
        ),
        key=lambda c: (c["outliers"], -c["size"], c["name"]),
    )
    return {
        "points": points_,
        "clusters": clusters,
        "missing": missing,
        "cards": len(cards),
        "can_embed": can_embed,
        "subdocs": len(units) or None,
        "params": {
            "profile": profile.name,
            "template": template,
            "boards": boards or [],
            "projection": projection,
            "points": points,
            **cluster,
        },
    }


def explain(
    keys: list[str],
    data: np.ndarray,
    labels: dict[str, str],
    points: list[dict[str, Any]],
    terms: dict[str, list[tuple[str, float]]],
) -> dict[str, dict[str, Any]]:
    """Why each cluster is what it is, from evidence rather than its 3-word name:
    - lists / boards: where its cards live, with shares (a cluster that is 90%
      one Trello list is grouping by location, not topic);
    - exemplars: the 3 members closest to the cluster's centroid in the model's
      own space (its most typical cards), and cohesion: their mean cosine to it;
    - terms: its top c-TF-IDF terms with weights (what the name is made from)."""
    unit = data.astype(np.float64)
    unit /= np.maximum(np.linalg.norm(unit, axis=1, keepdims=True), 1e-12)
    members: dict[str, list[int]] = {}
    for i, key in enumerate(keys):
        members.setdefault(labels[key], []).append(i)
    out: dict[str, dict[str, Any]] = {}
    for name, idx in members.items():
        size = len(idx)

        def top(
            field: str, idx: list[int] = idx, size: int = size
        ) -> list[dict[str, Any]]:
            counts = Counter((points[i][f"{field}_id"], points[i][field]) for i in idx)
            return [
                {"id": fid, "name": fname, "count": n, "share": round(n / size, 3)}
                for (fid, fname), n in counts.most_common(3)
            ]

        entry: dict[str, Any] = {
            "size": size,
            "lists": top("list"),
            "boards": top("board"),
            "distinct_lists": len({points[i]["list_id"] for i in idx}),
            "terms": terms.get(name, []),
        }
        if name != topics.OUTLIERS:
            centroid = unit[idx].mean(axis=0)
            centroid /= max(float(np.linalg.norm(centroid)), 1e-12)
            sims = unit[idx] @ centroid
            entry["cohesion"] = round(float(sims.mean()), 3)
            for j, i in enumerate(
                idx
            ):  # how typical each member is: cosine to the centroid
                points[i]["similarity"] = round(float(sims[j]), 3)
            entry["exemplars"] = [
                {
                    "id": points[idx[j]]["id"],
                    "name": points[idx[j]]["name"],
                    "board_id": points[idx[j]]["board_id"],
                    "similarity": round(float(sims[j]), 3),
                }
                for j in np.argsort(-sims)[:3]
            ]
        out[name] = entry
    return out


def compare(
    conn: sqlite3.Connection,
    profiles: list[EmbeddingProfile],
    template: str = "T3",
    boards: list[str] | None = None,
    can_embed: bool = True,
    progress: Callable[..., None] = lambda *_: None,
    **cluster: Any,
) -> dict[str, Any]:
    """Cluster the same cards with every profile; pairwise adjusted Rand index
    (1 = identical partitions, ~0 = no more agreement than chance)."""
    cluster = settings(**cluster)
    cards = scope_cards(conn, boards)
    labelings: dict[str, dict[str, str]] = {}
    summary = []
    for i, profile in enumerate(profiles):

        def step(
            message: str,
            done: int | None = None,
            total: int | None = None,
            i: int = i,
            name: str = profile.name,
        ) -> None:
            within = (
                done / total if done is not None and total else 0.0
            )  # e.g. embedding batches
            progress(
                f"model {i + 1}/{len(profiles)} ({name}): {message}",
                int(100 * (i + within)),
                100 * len(profiles),
            )

        keys, data, missing = scope_vectors(
            conn, profile, cards, template, can_embed, step
        )
        if len(keys) < 3:
            continue
        texts = {c["id"]: topics.naming_text(c) for c in cards}
        step(f"clustering {len(keys)} cards: {describe(cluster)}")
        result = topics.cluster(keys, data, texts, **cluster)
        labelings[profile.name] = result.labels
        summary.append(
            {
                "profile": profile.name,
                "clusters": result.topics,
                "outliers": result.outliers,
                "cards": len(keys),
                "missing": missing,
            }
        )
    names = list(labelings)
    common = (
        sorted(set.intersection(*(set(labelings[n]) for n in names))) if names else []
    )
    matrix = [
        [
            round(
                float(
                    adjusted_rand_score(
                        [labelings[a][c] for c in common],
                        [labelings[b][c] for c in common],
                    )
                ),
                3,
            )
            if common
            else None
            for b in names
        ]
        for a in names
    ]
    return {
        "profiles": names,
        "ari": matrix,
        "summary": summary,
        "common_cards": len(common),
    }


def to_json(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False)


def _toml(value: Any) -> str:
    """A TOML value (strings, numbers, booleans, lists of those); JSON's string
    escapes are valid TOML basic-string escapes."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml(v) for v in value) + "]"
    return json.dumps(str(value), ensure_ascii=False)


def board_definition(
    mode: str,
    profile: str,
    template: str,
    boards: list[str] | None,
    cluster: dict[str, Any],
    result: dict[str, Any] | None = None,
    taken_at: str = "",
    job_id: int | None = None,
    explore_url: str = "",
) -> str:
    """A synthetic-board definition (TOML) from the explorer's current parameters.

    live:     group_by = "cluster" with these parameters; the board re-clusters when
              your cards change (clusters and names may shift).
    snapshot: group_by = "fixed" with every card pinned to the cluster it is in now,
              typical-first, plus a [snapshot] table recording exactly how it was made."""
    cluster = settings(**cluster)
    described = describe(cluster)
    lines = []
    if mode == "live":
        lines.append(
            f"description = {_toml(f'Topics (live): {profile} · {template} · {described}')}"
        )
    elif mode == "snapshot":
        if not result or not result.get("points"):
            raise ValueError(
                "a snapshot needs a finished map; wait for the map to load"
            )
        if result.get("subdocs"):
            raise ValueError(
                "snapshots pin cards to clusters; switch points back to cards first"
            )
        lines.append(
            f"description = {_toml(f'Topics (snapshot {taken_at}): {profile} · {template} · {described}')}"
        )
        clustered = [c for c in result["clusters"] if not c["outliers"]]
        lines += [
            "",
            "[snapshot]",
            f"taken_at = {_toml(taken_at)}",
            f"profile = {_toml(profile)}",
            f"template = {_toml(template)}",
            f"settings = {_toml(described)}",
            f"clusters = {len(clustered)}",
            f"cards = {len(result['points'])}",
        ]
        if explore_url:
            lines.append(f"explore = {_toml(explore_url)}")
        if job_id is not None:
            lines.append(f"job = {job_id}")
    else:
        raise ValueError("mode must be live or snapshot")
    lines += ["", "[source]", 'status = "open"']
    if boards:
        lines.append(f"boards = {_toml(boards)}")
    lines += [
        "",
        "[layout]",
        'order_by = "original"',
        f"profile = {_toml(profile)}",
        f"template = {_toml(template)}",
    ]
    if mode == "live" and explore_url:
        lines.append(
            f"explore = {_toml(explore_url)}  # the explorer view this board was saved from"
        )
    if mode == "live":
        lines += [
            'group_by = "cluster"',
            f"cluster_method = {_toml(cluster['method'])}",
            f"clusters = {cluster['k']}",
            f"min_cluster_size = {cluster['min_cluster_size']}",
            f"min_samples = {cluster['min_samples'] or 0}  # 0: library default (= min_cluster_size)",
            f"cluster_selection = {_toml(cluster['selection'])}",
            f"cluster_reducer = {_toml(cluster['reducer'])}",
            f"cluster_dims = {cluster['dims']}",
            f"cluster_epsilon = {float(cluster['epsilon'])}",
        ]
    else:
        lines.append('group_by = "fixed"')
        members: dict[str, list[dict[str, Any]]] = {}
        for p in result["points"]:
            members.setdefault(p["cluster"], []).append(p)
        for c in result["clusters"]:
            ordered = sorted(
                members.get(c["name"], []), key=lambda p: -(p.get("similarity") or 0)
            )
            lines += [
                "",
                "[[layout.groups]]",
                f"name = {_toml(c['name'])}",
                f"cards = {_toml([p['id'] for p in ordered])}",
            ]
    return "\n".join(lines) + "\n"


def view_url(
    profile: str, params: dict[str, Any], projection: str = "pca", points: str = "cards"
) -> str:
    """The explorer page showing these settings (what the page itself puts in its URL).
    `params`: template, boards (ids) and any clustering settings."""
    cluster = settings(**{k: v for k, v in params.items() if k in CLUSTER_DEFAULTS})
    pairs = [("profile", profile), ("template", params["template"])]
    pairs += [("board", b) for b in params.get("boards") or []]
    pairs += [(k, "" if v is None else str(v)) for k, v in cluster.items()]
    pairs += [("points", points), ("projection", projection)]
    return "/explore?" + urlencode(pairs)


def save_board(
    conn: sqlite3.Connection,
    mode: str,
    name: str,
    profile: str,
    params: dict[str, Any],
    result: dict[str, Any] | None,
    url: str,
    job_id: int | None = None,
) -> int:
    """Turn an explorer view into a synthetic board (see `board_definition` for the
    modes); returns the definition's version. `params` as in `view_url`; `result`: the
    finished map, which a snapshot freezes."""
    text = board_definition(
        mode,
        profile,
        params["template"],
        params.get("boards"),
        {k: v for k, v in params.items() if k in CLUSTER_DEFAULTS},
        result,
        utcnow(),
        job_id,
        url,
    )
    return synthetic.define(conn, name, text)
