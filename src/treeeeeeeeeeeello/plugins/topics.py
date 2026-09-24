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
from dataclasses import dataclass

import numpy as np
from sklearn.cluster import HDBSCAN, KMeans
from sklearn.decomposition import PCA
from sklearn.feature_extraction.text import ENGLISH_STOP_WORDS, CountVectorizer

URL_RE = re.compile(r"https?://\S+|www\.\S+|\S+\.(com|org|net|io|co|ai|dev)(/\S*)?", re.IGNORECASE)
OUTLIERS = "(unclustered)"
# English stop words plus labels this project adds to texts (sub-document checklists start "Checklist: ").
STOP_WORDS = sorted(ENGLISH_STOP_WORDS | {"checklist", "labels"})


@dataclass(frozen=True)
class TopicResult:
    labels: dict[str, str]          # key -> topic name
    method: str
    topics: int
    outliers: int
    reassigned: dict[str, float]    # outlier key -> similarity to the topic it joined


def _unit(x: np.ndarray) -> np.ndarray:
    return x / np.maximum(np.linalg.norm(x, axis=1, keepdims=True), 1e-12)


REDUCERS = ("pca", "umap")
# numba's default threading layer aborts the whole process when entered from two
# threads at once ("Concurrent access has been detected"), so UMAP runs one at a time.
_NUMBA = threading.Lock()


def reduce(unit: np.ndarray, dims: int, seed: int = 42, reducer: str = "pca") -> np.ndarray:
    """Reduce to `dims` components before density clustering (0: keep the full space).

    pca: linear, keeps global variance. umap: BERTopic's documented default for
    HDBSCAN (n_neighbors=15, min_dist=0.0, metric="cosine"), which keeps local
    neighbourhoods dense; seeded, so single-threaded and reproducible."""
    if not dims or dims >= min(unit.shape):
        return unit
    if reducer == "umap":
        from umap import UMAP  # numba JIT: imported only when used

        with _NUMBA:
            return UMAP(n_neighbors=min(15, len(unit) - 1), n_components=dims, min_dist=0.0, metric="cosine",
                        random_state=seed, n_jobs=1).fit_transform(unit)
    if reducer != "pca":
        raise ValueError(f"unknown reducer {reducer!r}; use one of {REDUCERS}")
    return PCA(n_components=dims, random_state=seed).fit_transform(unit)


def hdbscan_labels(reduced: np.ndarray, min_cluster_size: int = 15, min_samples: int | None = 1,
                   selection: str = "eom", epsilon: float = 0.0) -> np.ndarray:
    return HDBSCAN(min_cluster_size=max(2, min_cluster_size), min_samples=min_samples,
                   cluster_selection_epsilon=epsilon, cluster_selection_method=selection,
                   copy=True).fit_predict(reduced)


def assign(unit: np.ndarray, method: str = "hdbscan", min_cluster_size: int = 15, k: int = 8, dims: int = 16,
           seed: int = 42, selection: str = "eom", min_samples: int | None = 1,
           epsilon: float = 0.0, reducer: str = "umap") -> np.ndarray:
    """Cluster ids per row of unit-normalised vectors (-1 = outlier).

    HDBSCAN parameters (hdbscan.readthedocs.io, "Parameter Selection"):
    min_cluster_size is "the smallest size grouping that you wish to consider a
    cluster"; min_samples defaults to min_cluster_size, and "the larger the value
    … the more conservative the clustering – more points will be declared as
    noise"; cluster_selection_epsilon merges clusters closer than it; "leaf"
    gives "many small homogeneous clusters", "eom" favours a few large ones."""
    if method == "kmeans":
        return KMeans(n_clusters=min(k, len(unit)), n_init=10, random_state=seed).fit_predict(unit)
    if method == "hdbscan":
        return hdbscan_labels(reduce(unit, dims, seed, reducer), min_cluster_size, min_samples, selection, epsilon)
    raise ValueError(f"unknown clustering method {method!r}; use hdbscan or kmeans")


def cluster(keys: list[str], vectors: np.ndarray, texts: dict[str, str], method: str = "hdbscan",
            min_cluster_size: int = 15, k: int = 8, dims: int = 16, seed: int = 42,
            selection: str = "eom", reassign_outliers: float | None = None, min_samples: int | None = 1,
            epsilon: float = 0.0, reducer: str = "umap") -> TopicResult:
    """`reassign_outliers`: None keeps outliers apart; a number is the minimum cosine
    similarity for moving an outlier into its nearest topic (opt-in)."""
    if len(keys) < 3:
        return TopicResult({key: "1 · all" for key in keys}, method, 1, 0, {})
    unit = _unit(vectors.astype(np.float64))
    assignment = assign(unit, method, min_cluster_size, k, dims, seed, selection, min_samples, epsilon, reducer)
    names = topic_names([texts.get(key, "") for key in keys], assignment)
    labels = {key: names.get(int(a), OUTLIERS) for key, a in zip(keys, assignment)}
    reassigned: dict[str, float] = {}
    if reassign_outliers is not None:
        reassigned = _reassign(keys, unit, assignment, names, labels, reassign_outliers)
    return TopicResult(labels, method, len(set(assignment) - {-1}), int((assignment == -1).sum()) - len(reassigned),
                       reassigned)


def _reassign(keys: list[str], unit: np.ndarray, assignment: np.ndarray, names: dict[int, str],
              labels: dict[str, str], min_similarity: float) -> dict[str, float]:
    """BERTopic-style outlier reduction by embeddings: an outlier joins the topic
    whose centroid it is most similar to, if that similarity ≥ min_similarity."""
    topic_ids = sorted(names)
    if not topic_ids:
        return {}
    centroids = _unit(np.vstack([unit[assignment == t].mean(axis=0) for t in topic_ids]))
    out = {}
    for i in np.flatnonzero(assignment == -1):
        sims = centroids @ unit[i]
        best = int(np.argmax(sims))
        if sims[best] >= min_similarity:
            labels[keys[i]] = names[topic_ids[best]]
            out[keys[i]] = round(float(sims[best]), 3)
    return out


def topic_names(texts: list[str], assignment: np.ndarray, top: int = 3) -> dict[int, str]:
    """c-TF-IDF: each topic's texts form one class document; a term's weight is its
    in-class frequency × log(1 + average words per class / its frequency across classes)."""
    topics = sorted(set(int(a) for a in assignment) - {-1})
    if not topics:
        return {}
    docs = [" ".join(URL_RE.sub(" ", t) for t, a in zip(texts, assignment) if a == topic) for topic in topics]
    vectorizer = CountVectorizer(stop_words=STOP_WORDS, token_pattern=r"(?u)\b[a-zA-Z][a-zA-Z0-9+#-]{2,}\b")
    try:
        counts = vectorizer.fit_transform(docs).toarray().astype(np.float64)
    except ValueError:  # no usable words at all
        return {topic: f"{i + 1} · misc" for i, topic in enumerate(topics)}
    tf = counts / np.maximum(counts.sum(axis=1, keepdims=True), 1)
    idf = np.log(1 + counts.sum(axis=1).mean() / np.maximum(counts.sum(axis=0), 1))
    weights = tf * idf
    vocab = vectorizer.get_feature_names_out()
    names = {}
    for i, topic in enumerate(topics):
        best = [vocab[j] for j in np.argsort(-weights[i])[:top] if weights[i, j] > 0]
        names[topic] = f"{i + 1} · {' / '.join(best) or 'misc'}"
    return names
