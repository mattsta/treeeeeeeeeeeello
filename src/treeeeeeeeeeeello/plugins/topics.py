"""Topic clustering of card embeddings, following BERTopic's documented pipeline:

1. reduce dimensionality before density clustering ("cluster models typically
   have difficulty handling high dimensional data"): UMAP by default, PCA as
   an option;
2. HDBSCAN: min_cluster_size = "the smallest size grouping that you wish to
   consider a cluster"; points that fit no cluster stay outliers instead of
   polluting a topic (k-means remains available when every card must land).
   The defaults (UMAP 16, min 15, min_samples 1, eom) were chosen from
   recorded `cluster sweep` measurements (docs: "Choosing clustering settings");
3. name topics with c-TF-IDF (class-based TF-IDF over each topic's texts),
   ignoring URLs and stop words.
Sources are listed in the project docs (clustering section).
"""

from __future__ import annotations

import re
import threading
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from sklearn.cluster import HDBSCAN, KMeans
from sklearn.decomposition import PCA
from sklearn.feature_extraction.text import ENGLISH_STOP_WORDS, CountVectorizer

from ..markdown import unescape_trello

URL_RE = re.compile(
    r"https?://\S+|www\.\S+|\S+\.(com|org|net|io|co|ai|dev)(/\S*)?", re.IGNORECASE
)
OUTLIERS = "(unclustered)"
LINK_TARGET_RE = re.compile(r"(?<=\])\([^)\s]*\)")  # the address in [words](address)
HOST_RE = re.compile(r"https?://([^/\s:]+)", re.IGNORECASE)
# English stop words plus labels this project adds to texts (sub-document checklists start "Checklist: ").
STOP_WORDS = sorted(ENGLISH_STOP_WORDS | {"checklist", "labels"})


@dataclass(frozen=True)
class TopicResult:
    labels: dict[str, str]  # key -> topic name
    method: str
    topics: int
    outliers: int
    reassigned: dict[str, float]  # outlier key -> similarity to the topic it joined
    terms: dict[str, list[tuple[str, float]]] = field(
        default_factory=dict
    )  # topic name -> c-TF-IDF terms


def _unit(x: np.ndarray) -> np.ndarray:
    return x / np.maximum(np.linalg.norm(x, axis=1, keepdims=True), 1e-12)


REDUCERS = ("pca", "umap")
# numba's default threading layer aborts the whole process when entered from two
# threads at once ("Concurrent access has been detected"), so UMAP runs one at a time.
_NUMBA = threading.Lock()


def reduce(
    unit: np.ndarray, dims: int, seed: int = 42, reducer: str = "pca"
) -> np.ndarray:
    """Reduce to `dims` components before density clustering (0: keep the full space).

    pca: linear, keeps global variance. umap: BERTopic's documented default for
    HDBSCAN (n_neighbors=15, min_dist=0.0, metric="cosine"), which keeps local
    neighbourhoods dense; seeded, so single-threaded and reproducible."""
    if not dims or dims >= min(unit.shape):
        return unit
    if reducer == "umap":
        from umap import UMAP  # numba JIT: imported only when used

        with _NUMBA:
            return UMAP(
                compatibility_layout=True,  # what the defaults were measured with
                n_neighbors=min(15, len(unit) - 1),
                n_components=dims,
                min_dist=0.0,
                metric="cosine",
                random_state=seed,
                n_jobs=1,
            ).fit_transform(unit)
    if reducer != "pca":
        raise ValueError(f"unknown reducer {reducer!r}; use one of {REDUCERS}")
    return PCA(n_components=dims, random_state=seed).fit_transform(unit)


def hdbscan_labels(
    reduced: np.ndarray,
    min_cluster_size: int = 15,
    min_samples: int | None = 1,
    selection: str = "eom",
    epsilon: float = 0.0,
) -> np.ndarray:
    return HDBSCAN(
        min_cluster_size=max(2, min_cluster_size),
        min_samples=min_samples,
        cluster_selection_epsilon=epsilon,
        cluster_selection_method=selection,
        copy=True,
    ).fit_predict(reduced)


def assign(
    unit: np.ndarray,
    method: str = "hdbscan",
    min_cluster_size: int = 15,
    k: int = 8,
    dims: int = 16,
    seed: int = 42,
    selection: str = "eom",
    min_samples: int | None = 1,
    epsilon: float = 0.0,
    reducer: str = "umap",
) -> np.ndarray:
    """Cluster ids per row of unit-normalised vectors (-1 = outlier).

    HDBSCAN parameters (hdbscan.readthedocs.io, "Parameter Selection"):
    min_cluster_size is "the smallest size grouping that you wish to consider a
    cluster"; min_samples defaults to min_cluster_size, and "the larger the value
    … the more conservative the clustering – more points will be declared as
    noise"; cluster_selection_epsilon merges clusters closer than it; "leaf"
    gives "many small homogeneous clusters", "eom" favours a few large ones."""
    if method == "kmeans":
        return KMeans(
            n_clusters=min(k, len(unit)), n_init=10, random_state=seed
        ).fit_predict(unit)
    if method == "hdbscan":
        return hdbscan_labels(
            reduce(unit, dims, seed, reducer),
            min_cluster_size,
            min_samples,
            selection,
            epsilon,
        )
    raise ValueError(f"unknown clustering method {method!r}; use hdbscan or kmeans")


def cluster(
    keys: list[str],
    vectors: np.ndarray,
    texts: dict[str, str],
    method: str = "hdbscan",
    min_cluster_size: int = 15,
    k: int = 8,
    dims: int = 16,
    seed: int = 42,
    selection: str = "eom",
    reassign_outliers: float | None = None,
    min_samples: int | None = 1,
    epsilon: float = 0.0,
    reducer: str = "umap",
) -> TopicResult:
    """`reassign_outliers`: None keeps outliers apart; a number is the minimum cosine
    similarity for moving an outlier into its nearest topic (opt-in)."""
    if len(keys) < 3:
        return TopicResult({key: "1 · all" for key in keys}, method, 1, 0, {})
    unit = _unit(vectors.astype(np.float64))
    assignment = assign(
        unit,
        method,
        min_cluster_size,
        k,
        dims,
        seed,
        selection,
        min_samples,
        epsilon,
        reducer,
    )
    ordered = [texts.get(key, "") for key in keys]
    terms = topic_terms(ordered, assignment)
    names = topic_names(ordered, assignment, terms=terms)
    labels = {key: names.get(int(a), OUTLIERS) for key, a in zip(keys, assignment)}
    reassigned: dict[str, float] = {}
    if reassign_outliers is not None:
        reassigned = _reassign(keys, unit, assignment, names, labels, reassign_outliers)
    return TopicResult(
        labels,
        method,
        len(set(assignment) - {-1}),
        int((assignment == -1).sum()) - len(reassigned),
        reassigned,
        {names[t]: terms[t] for t in names},
    )


def _reassign(
    keys: list[str],
    unit: np.ndarray,
    assignment: np.ndarray,
    names: dict[int, str],
    labels: dict[str, str],
    min_similarity: float,
) -> dict[str, float]:
    """BERTopic-style outlier reduction by embeddings: an outlier joins the topic
    whose centroid it is most similar to, if that similarity ≥ min_similarity."""
    topic_ids = sorted(names)
    if not topic_ids:
        return {}
    centroids = _unit(
        np.vstack([unit[assignment == t].mean(axis=0) for t in topic_ids])
    )
    out = {}
    for i in np.flatnonzero(assignment == -1):
        sims = centroids @ unit[i]
        best = int(np.argmax(sims))
        if sims[best] >= min_similarity:
            labels[keys[i]] = names[topic_ids[best]]
            out[keys[i]] = round(float(sims[best]), 3)
    return out


def topic_terms(
    texts: list[str], assignment: np.ndarray, top: int = 8
) -> dict[int, list[tuple[str, float]]]:
    """Class-based TF-IDF over *documents*, not raw word counts: a term's weight in
    a topic is the share of the topic's members that contain it × log(1 + all
    documents / documents containing it). Counting each member once keeps one
    long description (a log dump, an essay) from naming a topic of short cards.
    Returns each topic's top terms as (term, share of members containing it)."""
    topics = sorted({int(a) for a in assignment} - {-1})
    if not topics:
        return {}
    vectorizer = CountVectorizer(
        stop_words=STOP_WORDS,
        token_pattern=r"(?u)\b[a-zA-Z][a-zA-Z0-9+#-]{2,}\b",
        binary=True,
    )
    try:
        present = vectorizer.fit_transform(
            [URL_RE.sub(" ", LINK_TARGET_RE.sub(" ", t)) for t in texts]
        )  # documents × terms, 0/1
    except ValueError:  # no usable words at all
        return {topic: [] for topic in topics}
    df = np.asarray(present.sum(axis=0)).ravel()
    idf = np.log(1 + present.shape[0] / np.maximum(df, 1))
    vocab = vectorizer.get_feature_names_out()
    out: dict[int, list[tuple[str, float]]] = {}
    for topic in topics:
        rows = np.flatnonzero(assignment == topic)
        share = np.asarray(present[rows].sum(axis=0)).ravel() / max(len(rows), 1)
        weights = share * idf
        best = [
            j
            for j in np.argsort(-weights)[:top]
            if weights[j] > 0 and share[j] * len(rows) >= min(2, len(rows))
        ]
        out[topic] = [(str(vocab[j]), round(float(share[j]), 3)) for j in best]
    return out


def topic_names(
    texts: list[str],
    assignment: np.ndarray,
    top: int = 3,
    terms: dict[int, list[tuple[str, float]]] | None = None,
) -> dict[int, str]:
    """ "<n> · term / term / term" from each topic's top c-TF-IDF terms."""
    terms = terms if terms is not None else topic_terms(texts, assignment)
    names = {}
    for i, topic in enumerate(sorted(terms)):
        words = " / ".join(t for t, _ in terms[topic][:top])
        if (
            not words
        ):  # e.g. cards that are only links: name them by the sites they link to
            hosts = Counter(
                m.group(1).lower().removeprefix("www.")
                for t, a in zip(texts, assignment)
                if a == topic
                for m in HOST_RE.finditer(t)
            )
            words = " / ".join(f"{h} links" for h, _ in hosts.most_common(2)) or "misc"
        names[topic] = f"{i + 1} · {words}"
    return names


def naming_text(card: dict[str, Any]) -> str:
    """What a card contributes to its topic's name: its title and description
    (explorer, topic boards and compare all name topics from the same text)."""
    return f"{card.get('name') or ''}\n{unescape_trello(card.get('description') or '')}"
