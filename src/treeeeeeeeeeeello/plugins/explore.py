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
from collections.abc import Callable
from functools import lru_cache
from typing import Any

import numpy as np
from sklearn.decomposition import PCA
from sklearn.manifold import TSNE
from sklearn.metrics import adjusted_rand_score

from ..embedding.profiles import EmbeddingProfile
from . import cards as card_rows
from . import topics
from .vectors import Embedder
from .vectors import matrix as vectors_matrix

PROJECTIONS = ("pca", "tsne")
# topics.cluster keywords; min_samples None = the library default (= min_cluster_size)
CLUSTER_DEFAULTS: dict[str, Any] = {"method": "hdbscan", "min_cluster_size": 15, "min_samples": 1,
                                    "selection": "eom", "epsilon": 0.0, "dims": 16, "reducer": "umap", "k": 8}


def scope_cards(conn: sqlite3.Connection, boards: list[str] | None) -> list[dict[str, Any]]:
    return card_rows.load(conn, boards=boards or None, status="open")


def scope_vectors(conn: sqlite3.Connection, profile: EmbeddingProfile, cards: list[dict[str, Any]], template: str,
                  can_embed: bool, progress: Callable[..., None] = lambda *_: None
                  ) -> tuple[list[str], np.ndarray, int]:
    """Clustering-purpose vectors for the cards (embedding missing ones only if allowed)."""
    progress(f"{profile.name} {template}: loading vectors for {len(cards)} cards (embedding any that are new)")
    if can_embed:
        ids = Embedder(profile, conn, label="explore", progress=progress).embed_cards(
            cards, template, "clustering", skip_over_length=True)
    else:
        wanted = {c["id"] for c in cards}
        ids = {r["item_key"]: r["id"] for r in conn.execute(
            "SELECT id, item_key FROM embeddings WHERE profile = ? AND template = ? AND purpose = 'clustering'",
            (profile.name, template)) if r["item_key"] in wanted}
    keys, data = vectors_matrix(conn, ids)
    return keys, data, len(cards) - len(keys)


@lru_cache(maxsize=32)
def _project(digest: str, data_bytes: bytes, shape: tuple[int, int], method: str) -> np.ndarray:
    data = np.frombuffer(data_bytes, dtype=np.float32).reshape(shape).astype(np.float64)
    unit = data / np.maximum(np.linalg.norm(data, axis=1, keepdims=True), 1e-12)
    if method == "tsne":
        perplexity = max(5.0, min(30.0, (shape[0] - 1) / 3))
        return TSNE(n_components=2, metric="cosine", init="pca", perplexity=perplexity,
                    random_state=42).fit_transform(unit)
    return PCA(n_components=2, random_state=42).fit_transform(unit)


def settings(**given: Any) -> dict[str, Any]:
    """Clustering settings (topics.cluster keywords), defaults filled in; unknown keys rejected."""
    unknown = set(given) - set(CLUSTER_DEFAULTS)
    if unknown:
        raise ValueError(f"unknown clustering settings {sorted(unknown)}; use {sorted(CLUSTER_DEFAULTS)}")
    return {**CLUSTER_DEFAULTS, **{k: v for k, v in given.items() if v is not None or k == "min_samples"}}


def describe(cluster: dict[str, Any]) -> str:
    """Clustering settings in words, for progress lines."""
    if cluster["method"] == "kmeans":
        return f"k-means k={cluster['k']}"
    reduce = f"{cluster['reducer'].upper()} {cluster['dims']}" if cluster["dims"] else "full space"
    samples = "= min" if cluster["min_samples"] is None else cluster["min_samples"]
    return (f"{reduce} → HDBSCAN {cluster['selection']}, min size {cluster['min_cluster_size']},"
            f" min samples {samples}")


def explore(conn: sqlite3.Connection, profile: EmbeddingProfile, template: str = "T3",
            boards: list[str] | None = None, projection: str = "pca", can_embed: bool = True,
            progress: Callable[..., None] = lambda *_: None, **cluster: Any) -> dict[str, Any]:
    cluster = settings(**cluster)
    if projection not in PROJECTIONS:
        raise ValueError(f"projection must be one of {PROJECTIONS}")
    cards = scope_cards(conn, boards)
    keys, data, missing = scope_vectors(conn, profile, cards, template, can_embed, progress)
    if len(keys) < 3:
        return {"points": [], "clusters": [], "missing": missing, "cards": len(cards), "can_embed": can_embed,
                "params": {"profile": profile.name, "template": template}}
    by_id = {c["id"]: c for c in cards}
    texts = {cid: by_id[cid]["name"] or "" for cid in keys}
    progress(f"clustering {len(keys)} cards: {describe(cluster)}")
    result = topics.cluster(keys, data, texts, **cluster)
    progress(f"{result.topics} clusters, {result.outliers} unclustered; drawing the map ({projection})")
    digest = hashlib.sha256(data.tobytes()).hexdigest()
    xy = _project(digest, data.astype(np.float32).tobytes(), data.shape, projection)
    points = [{"id": cid, "x": round(float(x), 4), "y": round(float(y), 4), "cluster": result.labels[cid],
               "name": by_id[cid]["name"], "board": by_id[cid]["board"], "list": by_id[cid]["list"],
               "board_id": by_id[cid]["board_id"]} for cid, (x, y) in zip(keys, xy)]
    sizes: dict[str, int] = {}
    for p in points:
        sizes[p["cluster"]] = sizes.get(p["cluster"], 0) + 1
    clusters = sorted(({"name": n, "size": s, "outliers": n == topics.OUTLIERS} for n, s in sizes.items()),
                      key=lambda c: (c["outliers"], -c["size"], c["name"]))
    return {"points": points, "clusters": clusters, "missing": missing, "cards": len(cards), "can_embed": can_embed,
            "params": {"profile": profile.name, "template": template, "boards": boards or [],
                       "projection": projection, **cluster}}


def compare(conn: sqlite3.Connection, profiles: list[EmbeddingProfile], template: str = "T3",
            boards: list[str] | None = None, can_embed: bool = True,
            progress: Callable[..., None] = lambda *_: None, **cluster: Any) -> dict[str, Any]:
    """Cluster the same cards with every profile; pairwise adjusted Rand index
    (1 = identical partitions, ~0 = no more agreement than chance)."""
    cluster = settings(**cluster)
    cards = scope_cards(conn, boards)
    labelings: dict[str, dict[str, str]] = {}
    summary = []
    for i, profile in enumerate(profiles):
        def step(message: str, done: int | None = None, total: int | None = None, i: int = i,
                 name: str = profile.name) -> None:
            within = done / total if done is not None and total else 0.0  # e.g. embedding batches
            progress(f"model {i + 1}/{len(profiles)} ({name}): {message}", int(100 * (i + within)),
                     100 * len(profiles))

        keys, data, missing = scope_vectors(conn, profile, cards, template, can_embed, step)
        if len(keys) < 3:
            continue
        texts = {c["id"]: c["name"] or "" for c in cards}
        step(f"clustering {len(keys)} cards: {describe(cluster)}")
        result = topics.cluster(keys, data, texts, **cluster)
        labelings[profile.name] = result.labels
        summary.append({"profile": profile.name, "clusters": result.topics, "outliers": result.outliers,
                        "cards": len(keys), "missing": missing})
    names = list(labelings)
    common = sorted(set.intersection(*(set(labelings[n]) for n in names))) if names else []
    matrix = [[round(float(adjusted_rand_score([labelings[a][c] for c in common], [labelings[b][c] for c in common])), 3)
               if common else None for b in names] for a in names]
    return {"profiles": names, "ari": matrix, "summary": summary, "common_cards": len(common)}


def to_json(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False)
