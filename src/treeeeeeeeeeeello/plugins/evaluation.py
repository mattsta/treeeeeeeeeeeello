"""Retrieval evaluation with pooled, user-given relevance judgments.

Standard IR practice (e.g. TREC pooling; BEIR uses BM25 as its baseline):
every strategy (embedding profile × card template, plus BM25) ranks all cards
for each query; the top `depth` of every strategy are pooled; the user judges
the pool blind (0 not / 1 partly / 2 relevant); metrics are computed per
strategy from those judgments. Unjudged results count as not relevant, and
each strategy reports how much of its own top-k has been judged.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from collections import Counter
from collections.abc import Callable
from typing import Any

from ..embedding.profiles import EmbeddingProfile
from ..models import ModelError
from ..store import utcnow
from . import cards as card_rows
from .vectors import Embedder, card_context, compose, nearest

STARTER_QUERIES = [
    "database replication and backups",
    "deployment pipeline and server infrastructure",
    "monitoring and alerting when a system goes down",
    "rate limiting and concurrency limits",
    "slow queries and performance tuning",
    "authentication and login problems",
    "mobile layout and design polish",
    "documentation that needs writing",
    "customer feedback and feature requests",
    "hiring and interviews",
    "budget and invoices",
    "travel plans",
    "recipes and meal planning",
    "exercise and training plan",
    "books and articles to read",
    "home repairs and maintenance",
    "gift ideas",
    "blog post ideas",
    "learning a new language",
    "weekend personal goals",
]

TOKEN_RE = re.compile(r"[a-z0-9]+")


def seed_queries(conn: sqlite3.Connection) -> int:
    added = 0
    for text in STARTER_QUERIES:
        cur = conn.execute("INSERT OR IGNORE INTO eval_queries (text, created_at) VALUES (?, ?)", (text, utcnow()))
        added += cur.rowcount
    conn.commit()
    return added


def queries(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(
        "SELECT q.id, q.text, q.note,"
        " (SELECT count(DISTINCT card_id) FROM eval_judgments j WHERE j.query_id = q.id) AS judged"
        " FROM eval_queries q WHERE q.retired = 0 ORDER BY q.id")]


def add_query(conn: sqlite3.Connection, text: str) -> None:
    conn.execute("INSERT OR IGNORE INTO eval_queries (text, created_at) VALUES (?, ?)", (text.strip(), utcnow()))
    conn.commit()


def judge(conn: sqlite3.Connection, query_id: int, card_id: str, grade: int) -> None:
    if grade not in (0, 1, 2):
        raise ValueError("grade must be 0 (not), 1 (partly) or 2 (relevant)")
    conn.execute("INSERT INTO eval_judgments (query_id, card_id, grade, at) VALUES (?, ?, ?, ?)",
                 (query_id, card_id, grade, utcnow()))
    conn.commit()


def judgments(conn: sqlite3.Connection, query_id: int | None = None) -> dict[tuple[int, str], int]:
    """Latest grade per (query, card)."""
    where, params = ("WHERE query_id = ?", [query_id]) if query_id else ("", [])
    return {(r["query_id"], r["card_id"]): r["grade"] for r in conn.execute(
        f"SELECT query_id, card_id, grade FROM eval_judgments {where} ORDER BY id", params)}


def _bm25(docs: dict[str, str], query: str, k1: float = 1.5, b: float = 0.75) -> list[tuple[str, float]]:
    tokenized = {key: TOKEN_RE.findall(text.lower()) for key, text in docs.items()}
    n = len(tokenized)
    avgdl = sum(len(t) for t in tokenized.values()) / max(n, 1)
    df = Counter(term for toks in tokenized.values() for term in set(toks))
    terms = TOKEN_RE.findall(query.lower())
    scores = []
    for key, toks in tokenized.items():
        tf = Counter(toks)
        score = 0.0
        for term in terms:
            if term in tf:
                idf = math.log(1 + (n - df[term] + 0.5) / (df[term] + 0.5))
                score += idf * tf[term] * (k1 + 1) / (tf[term] + k1 * (1 - b + b * len(toks) / max(avgdl, 1e-9)))
        scores.append((key, score))
    return sorted(scores, key=lambda s: -s[1])


def run(conn: sqlite3.Connection, profiles: list[EmbeddingProfile], templates: list[str], depth: int = 10,
        bm25_template: str = "T3", progress: Callable[[str], None] = lambda _m: None) -> int:
    """Rank all open cards for every active query under every strategy; store the top `depth`."""
    cards = card_rows.load(conn, status="open")
    qs = queries(conn)
    if not qs:
        raise ValueError("no eval queries; run `eval seed` or add some")
    strategies = [f"{p.name}/{t}" for p in profiles for t in templates] + [f"bm25/{bm25_template}"]
    seq, op = card_rows.input_snapshot(conn)
    cur = conn.execute("INSERT INTO eval_runs (started_at, strategies, depth, input_seq, input_op) VALUES (?, ?, ?, ?, ?)",
                       (utcnow(), json.dumps(strategies), depth, seq, op))
    run_id = int(cur.lastrowid or 0)
    conn.commit()
    coverage: dict[str, dict[str, Any]] = {}

    def store(strategy: str, query_id: int, ranked: list[tuple[str, float]]) -> None:
        conn.executemany("INSERT INTO eval_results (run_id, strategy, query_id, rank, card_id, score) VALUES (?, ?, ?, ?, ?, ?)",
                         [(run_id, strategy, query_id, i + 1, cid, round(s, 5)) for i, (cid, s) in enumerate(ranked[:depth])])

    for profile in profiles:
        embedder = Embedder(profile, conn, progress=progress, label=f"eval run {run_id}")
        for template in templates:
            strategy = f"{profile.name}/{template}"
            progress(f"{strategy}: embedding {len(cards)} cards")
            try:
                ids = embedder.embed_cards(cards, template, "document", skip_over_length=True)
            except ModelError as exc:
                coverage[strategy] = {"cards": 0, "skipped": len(cards), "error": str(exc)[:200]}
                continue
            coverage[strategy] = {"cards": len(ids), "skipped": len(embedder.skipped)}
            for q in qs:
                store(strategy, q["id"], nearest(conn, embedder.embed_query(q["text"]), ids, k=depth))
            conn.commit()

    ctx = card_context(conn, [c["id"] for c in cards]) if bm25_template in ("T4", "T5") else {}
    docs = {c["id"]: compose(c, bm25_template, ctx.get(c["id"])) for c in cards}
    coverage[f"bm25/{bm25_template}"] = {"cards": len(docs), "skipped": 0}
    for q in qs:
        store(f"bm25/{bm25_template}", q["id"], [r for r in _bm25(docs, q["text"]) if r[1] > 0])
    conn.execute("UPDATE eval_runs SET finished_at = ?, coverage = ? WHERE id = ?",
                 (utcnow(), json.dumps(coverage), run_id))
    conn.commit()
    return run_id


def latest_run(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM eval_runs WHERE finished_at IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
    return dict(row) if row else None


def pool(conn: sqlite3.Connection, run_id: int, query_id: int) -> list[dict[str, Any]]:
    """The union of every strategy's top-k for a query, in a stable blind order
    (by card id hash, not by any strategy's rank), with per-strategy ranks."""
    ranks: dict[str, dict[str, tuple[int, float]]] = {}
    for r in conn.execute("SELECT strategy, rank, card_id, score FROM eval_results WHERE run_id = ? AND query_id = ?",
                          (run_id, query_id)):
        ranks.setdefault(r["card_id"], {})[r["strategy"]] = (r["rank"], r["score"])
    grades = judgments(conn, query_id)
    found = {c["id"]: c for c in card_rows.load_by_ids(conn, list(ranks))}
    out = []
    for card_id in sorted(ranks, key=lambda c: hashlib.sha1(f"{query_id}:{c}".encode()).hexdigest()):
        card = found.get(card_id, {"id": card_id, "name": "(card no longer present)"})
        out.append({"card": card, "ranks": ranks[card_id], "grade": grades.get((query_id, card_id))})
    return out


def metrics(conn: sqlite3.Connection, run_id: int, k: int = 10) -> list[dict[str, Any]]:
    run_row = conn.execute("SELECT strategies, coverage FROM eval_runs WHERE id = ?", (run_id,)).fetchone()
    strategies = json.loads(run_row["strategies"])
    coverage = json.loads(run_row["coverage"] or "{}")
    grades = judgments(conn)
    results: dict[tuple[str, int], list[str]] = {}
    for r in conn.execute("SELECT strategy, query_id, card_id FROM eval_results WHERE run_id = ? ORDER BY rank",
                          (run_id,)):
        results.setdefault((r["strategy"], r["query_id"]), []).append(r["card_id"])
    judged_queries = sorted({q for (q, _), g in grades.items() if g > 0})
    out = []
    for strategy in strategies:
        recalls, rrs, ndcgs, judged_frac = [], [], [], []
        for q in judged_queries:
            ranked = results.get((strategy, q), [])[:k]
            relevant = {c for (qq, c), g in grades.items() if qq == q and g > 0}
            gains = [grades.get((q, c), 0) for c in ranked]
            recalls.append(len(relevant & set(ranked)) / len(relevant))
            rrs.append(next((1 / (i + 1) for i, g in enumerate(gains) if g > 0), 0.0))
            ideal = sorted((g for (qq, _), g in grades.items() if qq == q), reverse=True)[:k]
            dcg = sum(g / math.log2(i + 2) for i, g in enumerate(gains))
            idcg = sum(g / math.log2(i + 2) for i, g in enumerate(ideal)) or 1.0
            ndcgs.append(dcg / idcg)
            judged_frac.append(sum(1 for c in ranked if (q, c) in grades) / max(len(ranked), 1))
        n = len(judged_queries)
        cov = coverage.get(strategy, {})
        out.append({"strategy": strategy, "queries": n,
                    f"recall@{k}": round(sum(recalls) / n, 3) if n else None,
                    "mrr": round(sum(rrs) / n, 3) if n else None,
                    f"ndcg@{k}": round(sum(ndcgs) / n, 3) if n else None,
                    "top_k_judged": round(sum(judged_frac) / n, 2) if n else None,
                    "cards_covered": cov.get("cards"), "cards_skipped": cov.get("skipped"),
                    "error": cov.get("error")})
    return sorted(out, key=lambda m: -(m.get(f"ndcg@{k}") or 0))
