"""Topic clustering of card embeddings, following BERTopic's documented pipeline:

1. reduce dimensionality before density clustering ("cluster models typically
   have difficulty handling high dimensional data"); UMAP isn't available on
   free-threaded Python (numba), so PCA is used, as scikit-learn recommends
   before clustering high-dimensional data;
2. HDBSCAN: min_cluster_size = "the smallest size grouping that you wish to
   consider a cluster"; points that fit no cluster stay outliers instead of
   polluting a topic (k-means remains available when every card must land);
3. name topics with c-TF-IDF (class-based TF-IDF over each topic's texts),
   ignoring URLs and stop words.
Sources are listed in the project docs (clustering section).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import numpy as np
from sklearn.cluster import HDBSCAN, KMeans
from sklearn.decomposition import PCA
from sklearn.feature_extraction.text import CountVectorizer

URL_RE = re.compile(r"https?://\S+|www\.\S+|\S+\.(com|org|net|io|co|ai|dev)(/\S*)?", re.IGNORECASE)
OUTLIERS = "(unclustered)"


@dataclass(frozen=True)
class TopicResult:
    labels: dict[str, str]          # key -> topic name
    method: str
    topics: int
    outliers: int
    reassigned: dict[str, float]    # outlier key -> similarity to the topic it joined


def _unit(x: np.ndarray) -> np.ndarray:
    return x / np.maximum(np.linalg.norm(x, axis=1, keepdims=True), 1e-12)


def cluster(keys: list[str], vectors: np.ndarray, texts: dict[str, str], method: str = "hdbscan",
            min_cluster_size: int = 8, k: int = 8, dims: int = 16, seed: int = 42,
            selection: str = "leaf", reassign_outliers: float | None = None) -> TopicResult:
    """`reassign_outliers`: None keeps outliers apart; a number is the minimum cosine
    similarity for moving an outlier into its nearest topic (opt-in)."""
    if len(keys) < 3:
        return TopicResult({key: "1 · all" for key in keys}, method, 1, 0, {})
    unit = _unit(vectors.astype(np.float64))
    if method == "kmeans":
        assignment = KMeans(n_clusters=min(k, len(keys)), n_init=10, random_state=seed).fit_predict(unit)
    elif method == "hdbscan":
        reduced = PCA(n_components=min(dims, len(keys) - 1, unit.shape[1]), random_state=seed).fit_transform(unit)
        # "leaf" gives "many small homogeneous clusters" (HDBSCAN docs); "eom" favours a few big ones.
        assignment = HDBSCAN(min_cluster_size=max(2, min_cluster_size),
                             cluster_selection_method=selection).fit_predict(reduced)
    else:
        raise ValueError(f"unknown clustering method {method!r}; use hdbscan or kmeans")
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
    vectorizer = CountVectorizer(stop_words="english", token_pattern=r"(?u)\b[a-zA-Z][a-zA-Z0-9+#-]{2,}\b")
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
