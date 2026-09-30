"""Clustering parameter sweep: measure settings instead of trusting defaults.

Runs topics.assign over a grid of settings on the same card vectors and
reports, per setting:

- clusters, noise % (HDBSCAN outliers), largest cluster %, median size: the
  shape of the result;
- silhouette: cosine silhouette of the clustered cards in the model's full
  space (outliers excluded). An internal index, favouring compact,
  well-separated groups; comparable across settings on the same vectors only;
- list NMI: normalised mutual information between clusters and the Trello
  lists the clustered cards sit in. A weak external signal: lists are one
  human grouping, not ground truth for topics;
- stability: mean adjusted Rand index between the full run and runs on random
  80% subsamples (outliers count as a label). Settings that only reflect noise
  in the data do not reproduce (bootstrap stability, as in Hennig's clusterboot).

scikit-learn has no density-based validity index (DBCV). A setting is adopted
by reading its clusters in the explorer, not from one number.
"""

from __future__ import annotations

import itertools
import json
import sqlite3
import time
from collections.abc import Callable
from typing import Any

import numpy as np
from sklearn.metrics import (
    adjusted_rand_score,
    normalized_mutual_info_score,
    silhouette_score,
)

from ..embedding.profiles import EmbeddingProfile
from ..store import utcnow
from . import subdocs, topics
from .explore import scope_cards, scope_vectors

# Reductions before HDBSCAN: (reducer, dims); ("pca", 0) = the full space.
REDUCTIONS: tuple[tuple[str, int], ...] = (
    ("pca", 5),
    ("pca", 10),
    ("pca", 16),
    ("pca", 32),
    ("pca", 0),
    ("umap", 5),
    ("umap", 10),
    ("umap", 16),
)
HDBSCAN_GRID: dict[str, tuple[Any, ...]] = {
    "min_cluster_size": (5, 8, 15),
    "min_samples": (1, 3, 5, None),  # None: = min_cluster_size (the library default)
    "selection": ("leaf", "eom"),
    "epsilon": (0.0,),
}
KMEANS_K = (8, 15, 25)
SUBSAMPLES = 3
FRACTION = 0.8


def settings(
    reductions: tuple[tuple[str, int], ...] = REDUCTIONS,
    grid: dict[str, tuple[Any, ...]] | None = None,
    kmeans_k: tuple[int, ...] = KMEANS_K,
) -> list[dict[str, Any]]:
    grid = grid or HDBSCAN_GRID
    out = [
        {
            "method": "hdbscan",
            "reducer": reducer,
            "dims": dims,
            **dict(zip(grid, values)),
        }
        for reducer, dims in reductions
        for values in itertools.product(*grid.values())
    ]
    return out + [{"method": "kmeans", "k": k} for k in kmeans_k]


class Reductions:
    """Each (reducer, dims) projection computed once for the full set and once per
    subsample, then shared by every HDBSCAN setting (reducing is the slow part)."""

    def __init__(self, unit: np.ndarray, samples: list[np.ndarray], seed: int = 42):
        self.unit, self.samples, self.seed = unit, samples, seed
        self.cache: dict[tuple[str, int, int], np.ndarray] = {}
        self.seconds: dict[tuple[str, int], float] = {}

    def get(self, reducer: str, dims: int, sample: int = -1) -> np.ndarray:
        key = (reducer, dims, sample)
        if key not in self.cache:
            started = time.perf_counter()
            rows = self.unit if sample < 0 else self.unit[self.samples[sample]]
            self.cache[key] = topics.reduce(rows, dims, self.seed, reducer)
            if sample < 0:
                self.seconds[(reducer, dims)] = time.perf_counter() - started
        return self.cache[key]


def _labels(red: Reductions, s: dict[str, Any], sample: int = -1) -> np.ndarray:
    if s["method"] == "kmeans":
        rows = red.unit if sample < 0 else red.unit[red.samples[sample]]
        return topics.assign(rows, "kmeans", k=s["k"])
    return topics.hdbscan_labels(
        red.get(s["reducer"], s["dims"], sample),
        s["min_cluster_size"],
        s["min_samples"],
        s["selection"],
        s["epsilon"],
    )


def measure(red: Reductions, lists: np.ndarray, s: dict[str, Any]) -> dict[str, Any]:
    unit = red.unit
    if s["method"] == "hdbscan":
        red.get(
            s["reducer"], s["dims"]
        )  # reduce first, so "seconds" is the clustering alone
    started = time.perf_counter()
    labels = _labels(red, s)
    elapsed = time.perf_counter() - started
    n = len(labels)
    clustered = labels != -1
    sizes = (
        np.bincount(labels[clustered]) if clustered.any() else np.array([], dtype=int)
    )
    sizes = sizes[sizes > 0]
    two = len(sizes) >= 2
    stability = [
        adjusted_rand_score(labels[idx], _labels(red, s, i))
        for i, idx in enumerate(red.samples)
    ]
    return {
        **s,
        "clusters": len(sizes),
        "noise_pct": round(100 * float((~clustered).mean()), 1),
        "largest_pct": round(100 * float(sizes.max()) / n, 1) if len(sizes) else 0.0,
        "median_size": int(np.median(sizes)) if len(sizes) else 0,
        "silhouette": round(
            float(
                silhouette_score(unit[clustered], labels[clustered], metric="cosine")
            ),
            3,
        )
        if two and clustered.sum() > len(sizes)
        else None,
        "list_nmi": round(
            float(normalized_mutual_info_score(lists[clustered], labels[clustered])), 3
        )
        if two
        else None,
        "stability": round(float(np.mean(stability)), 3) if stability else None,
        "seconds": round(elapsed, 2),
    }


def sweep(
    conn: sqlite3.Connection,
    profile: EmbeddingProfile,
    template: str = subdocs.CLUSTER_TEMPLATE,
    boards: list[str] | None = None,
    grid: list[dict[str, Any]] | None = None,
    subsamples: int = SUBSAMPLES,
    can_embed: bool = True,
    progress: Callable[..., None] = lambda *_: None,
) -> dict[str, Any]:
    cards = scope_cards(conn, boards)
    keys, data, missing = scope_vectors(conn, profile, cards, template, can_embed)
    by_id = {c["id"]: c for c in cards}
    list_of = {cid: f"{by_id[cid]['board_id']}/{by_id[cid]['list']}" for cid in keys}
    codes = {name: i for i, name in enumerate(sorted(set(list_of.values())))}
    lists = np.array([codes[list_of[cid]] for cid in keys])
    unit = data.astype(np.float64)
    unit /= np.maximum(np.linalg.norm(unit, axis=1, keepdims=True), 1e-12)
    rng = np.random.default_rng(42)
    samples = [
        np.sort(rng.choice(len(unit), size=int(len(unit) * FRACTION), replace=False))
        for _ in range(subsamples)
    ]
    red = Reductions(unit, samples)
    rows = []
    todo = grid or settings()
    for i, s in enumerate(todo, 1):
        rows.append(measure(red, lists, s))
        progress(
            f"sweep {profile.name} {template}: setting {i}/{len(todo)}", i, len(todo)
        )
    return {
        "profile": profile.name,
        "template": template,
        "cards": len(keys),
        "missing": missing,
        "lists": len(codes),
        "rows": rows,
        "reduce_seconds": {
            f"{r}/{d}": round(t, 2) for (r, d), t in red.seconds.items()
        },
    }


def record(
    conn: sqlite3.Connection,
    result: dict[str, Any],
    boards: list[str] | None,
    subsamples: int,
    seconds: float,
) -> int:
    cur = conn.execute(
        "INSERT INTO cluster_sweeps (profile, template, scope, cards, missing, lists, subsamples, rows, seconds,"
        " created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            result["profile"],
            result["template"],
            json.dumps(boards or []),
            result["cards"],
            result["missing"],
            result["lists"],
            subsamples,
            json.dumps(result["rows"]),
            round(seconds, 1),
            utcnow(),
        ),
    )
    conn.commit()
    return int(cur.lastrowid or 0)


def latest(
    conn: sqlite3.Connection, template: str | None = None
) -> list[dict[str, Any]]:
    """The newest recorded sweep per profile × template × scope."""
    where, params = "", []
    if template:
        where, params = "WHERE template = ?", [template]
    rows = conn.execute(
        f"SELECT * FROM cluster_sweeps WHERE id IN (SELECT max(id) FROM cluster_sweeps {where}"
        " GROUP BY profile, template, scope) ORDER BY template, profile",
        params,
    ).fetchall()
    return [
        {**dict(r), "scope": json.loads(r["scope"]), "rows": json.loads(r["rows"])}
        for r in rows
    ]
