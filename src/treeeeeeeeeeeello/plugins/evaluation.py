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
from ..embedding.server import ServerError
from ..jobs import nested
from ..models import ModelError
from ..store import utcnow
from . import cards as card_rows
from .semantic import Ranker
from .vectors import Embedder, card_context, compose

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
    """Add the starter queries to a store that has none; returns how many."""
    if conn.execute("SELECT 1 FROM eval_queries LIMIT 1").fetchone():
        return 0
    added = 0
    for text in STARTER_QUERIES:
        cur = conn.execute(
            "INSERT OR IGNORE INTO eval_queries (text, created_at) VALUES (?, ?)",
            (text, utcnow()),
        )
        added += cur.rowcount
    conn.commit()
    return added


def queries(conn: sqlite3.Connection, retired: bool = False) -> list[dict[str, Any]]:
    """The queries in use (or, instead, the retired ones)."""
    return [
        dict(r)
        for r in conn.execute(
            "SELECT q.id, q.text, q.note,"
            " (SELECT count(DISTINCT card_id) FROM eval_judgments j WHERE j.query_id = q.id) AS judged"
            " FROM eval_queries q WHERE q.retired = ? ORDER BY q.id",
            (int(retired),),
        )
    ]


def add_query(conn: sqlite3.Connection, text: str) -> int:
    """Add a query and return its id; adding a retired one again brings it back."""
    text = text.strip()
    if not text:
        raise ValueError("a query needs some text")
    conn.execute(
        "INSERT INTO eval_queries (text, created_at) VALUES (?, ?)"
        " ON CONFLICT (text) DO UPDATE SET retired = 0",
        (text, utcnow()),
    )
    conn.commit()
    return int(
        conn.execute("SELECT id FROM eval_queries WHERE text = ?", (text,)).fetchone()[
            0
        ]
    )


def find_query(conn: sqlite3.Connection, ref: str) -> dict[str, Any]:
    """A query by its number or its exact text (any case), retired ones included."""
    ref = ref.strip()
    row = None
    if ref.isdecimal():
        row = conn.execute(
            "SELECT id, text, retired FROM eval_queries WHERE id = ?", (int(ref),)
        ).fetchone()
    row = (
        row
        or conn.execute(
            "SELECT id, text, retired FROM eval_queries WHERE text = ? COLLATE NOCASE"
            " ORDER BY retired LIMIT 1",
            (ref,),
        ).fetchone()
    )
    if row is None:
        raise LookupError(f"no eval query {ref!r}")
    return dict(row)


def retire_query(conn: sqlite3.Connection, query_id: int, retired: bool = True) -> None:
    """Leave a query out of new runs, grading and metrics (or use it again). Its
    results and grades are kept."""
    done = conn.execute(
        "UPDATE eval_queries SET retired = ? WHERE id = ?", (int(retired), query_id)
    )
    conn.commit()
    if not done.rowcount:
        raise LookupError(f"no eval query {query_id}")


def judge(conn: sqlite3.Connection, query_id: int, card_id: str, grade: int) -> None:
    if grade not in (0, 1, 2):
        raise ValueError("grade must be 0 (not), 1 (partly) or 2 (relevant)")
    if not conn.execute(
        "SELECT 1 FROM eval_queries WHERE id = ?", (query_id,)
    ).fetchone():
        raise LookupError(f"no eval query {query_id}")
    conn.execute(
        "INSERT INTO eval_judgments (query_id, card_id, grade, at) VALUES (?, ?, ?, ?)",
        (query_id, card_id, grade, utcnow()),
    )
    conn.commit()


def judgments(
    conn: sqlite3.Connection, query_id: int | None = None
) -> dict[tuple[int, str], int]:
    """Latest grade per (query, card)."""
    where, params = ("WHERE query_id = ?", [query_id]) if query_id else ("", [])
    return {
        (r["query_id"], r["card_id"]): r["grade"]
        for r in conn.execute(
            f"SELECT query_id, card_id, grade FROM eval_judgments {where} ORDER BY id",
            params,
        )
    }


def _bm25(
    docs: dict[str, str], query: str, k1: float = 1.5, b: float = 0.75
) -> list[tuple[str, float]]:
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
                score += (
                    idf
                    * tf[term]
                    * (k1 + 1)
                    / (tf[term] + k1 * (1 - b + b * len(toks) / max(avgdl, 1e-9)))
                )
        scores.append((key, score))
    return sorted(scores, key=lambda s: -s[1])


# Card texts and sub-document strategies an eval run compares by default (× every profile, + BM25).
DEFAULT_TEMPLATES = ("T0", "T2", "T3", "T5", "U-mean", "U-head", "U-max")


def run(
    conn: sqlite3.Connection,
    profiles: list[EmbeddingProfile],
    templates: list[str],
    depth: int = 10,
    bm25_template: str = "T3",
    progress: Callable[..., None] = lambda *_: None,
) -> int:
    """Rank all open cards for every active query under every strategy; store the top `depth`."""
    cards = card_rows.load(conn, status="open")
    qs = queries(conn)
    if not qs:
        raise ValueError("no eval queries; run `eval seed` or add some")
    strategies = [f"{p.name}/{t}" for p in profiles for t in templates] + [
        f"bm25/{bm25_template}"
    ]
    seq, op = card_rows.input_snapshot(conn)
    cur = conn.execute(
        "INSERT INTO eval_runs (started_at, strategies, depth, input_seq, input_op) VALUES (?, ?, ?, ?, ?)",
        (utcnow(), json.dumps(strategies), depth, seq, op),
    )
    run_id = int(cur.lastrowid or 0)
    conn.commit()
    coverage: dict[str, dict[str, Any]] = {}

    def store(strategy: str, query_id: int, ranked: list[tuple[str, float]]) -> None:
        conn.executemany(
            "INSERT INTO eval_results (run_id, strategy, query_id, rank, card_id, score) VALUES (?, ?, ?, ?, ?, ?)",
            [
                (run_id, strategy, query_id, i + 1, cid, round(s, 5))
                for i, (cid, s) in enumerate(ranked[:depth])
            ],
        )

    total = len(profiles) * len(templates)
    for pi, profile in enumerate(profiles):
        for ti, template in enumerate(templates):
            strategy = f"{profile.name}/{template}"
            step = nested(
                progress, pi * len(templates) + ti, total, f"strategy {strategy}"
            )
            embedder = Embedder(
                profile, conn, progress=step, label=f"eval run {run_id}"
            )
            step(
                f"vectors for {len(cards)} cards (embedding any that are new), then {len(qs)} queries"
            )
            try:
                ranker = Ranker(
                    embedder, cards, template
                )  # same ranking as search (incl. U-max / MaxP)
            except ServerError:
                raise  # no server: a run without this model would compare nothing fairly
            except ModelError as exc:
                coverage[strategy] = {
                    "cards": 0,
                    "skipped": len(cards),
                    "error": str(exc)[:200],
                }
                continue
            coverage[strategy] = {
                "cards": len(cards) - ranker.skipped,
                "skipped": ranker.skipped,
            }
            for q in qs:
                store(
                    strategy,
                    q["id"],
                    [(cid, sim) for cid, sim, _ in ranker.text(q["text"], depth)],
                )
            conn.commit()

    ctx = (
        card_context(conn, [c["id"] for c in cards])
        if bm25_template in ("T4", "T5")
        else {}
    )
    docs = {c["id"]: compose(c, bm25_template, ctx.get(c["id"])) for c in cards}
    coverage[f"bm25/{bm25_template}"] = {"cards": len(docs), "skipped": 0}
    for q in qs:
        store(
            f"bm25/{bm25_template}",
            q["id"],
            [r for r in _bm25(docs, q["text"]) if r[1] > 0],
        )
    conn.execute(
        "UPDATE eval_runs SET finished_at = ?, coverage = ? WHERE id = ?",
        (utcnow(), json.dumps(coverage), run_id),
    )
    conn.commit()
    return run_id


def latest_run(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM eval_runs WHERE finished_at IS NOT NULL ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return dict(row) if row else None


def pool(conn: sqlite3.Connection, run_id: int, query_id: int) -> list[dict[str, Any]]:
    """The union of every strategy's top-k for a query, in a stable blind order
    (by card id hash, not by any strategy's rank), with per-strategy ranks."""
    ranks: dict[str, dict[str, tuple[int, float]]] = {}
    for r in conn.execute(
        "SELECT strategy, rank, card_id, score FROM eval_results WHERE run_id = ? AND query_id = ?",
        (run_id, query_id),
    ):
        ranks.setdefault(r["card_id"], {})[r["strategy"]] = (r["rank"], r["score"])
    grades = judgments(conn, query_id)
    found = {c["id"]: c for c in card_rows.load_by_ids(conn, list(ranks))}
    out = []
    for card_id in sorted(
        ranks, key=lambda c: hashlib.sha1(f"{query_id}:{c}".encode()).hexdigest()
    ):
        card = found.get(card_id, {"id": card_id, "name": "(card no longer present)"})
        out.append(
            {
                "card": card,
                "ranks": ranks[card_id],
                "grade": grades.get((query_id, card_id)),
            }
        )
    return out


def candidates(
    conn: sqlite3.Connection, run_id: int, query_id: int
) -> list[dict[str, Any]]:
    """The pool to grade, blind: the same order as `pool`, and nothing about which
    strategies found a card, how many did, or where they ranked it."""
    out = []
    for item in pool(conn, run_id, query_id):
        card = item["card"]
        out.append(
            {
                "query_id": query_id,
                "card_id": card["id"],
                "ref": card.get("short_link") or card["id"],
                "name": card["name"],
                "board": card.get("board"),
                "list": card.get("list"),
                "description": card.get("description") or "",
                "grade": item["grade"],
            }
        )
    return out


def to_grade(
    conn: sqlite3.Connection, run_id: int, query_id: int | None = None
) -> list[dict[str, Any]]:
    """What is left to grade, blind, query by query (or for one query), each with the
    query's text."""
    chosen = [q for q in queries(conn) if query_id in (None, q["id"])]
    return [
        {"query": q["text"], **c}
        for q in chosen
        for c in candidates(conn, run_id, q["id"])
        if c["grade"] is None
    ]


def progress(conn: sqlite3.Connection, run_id: int) -> dict[int, dict[str, int]]:
    """Per query in use: how many cards were pooled, and how many of those are graded."""
    out: dict[int, dict[str, int]] = {}
    for r in conn.execute(
        """
            SELECT p.query_id, count(*) AS pooled,
                   sum(EXISTS (SELECT 1 FROM eval_judgments j WHERE j.query_id = p.query_id AND j.card_id = p.card_id))
                     AS judged
            FROM (SELECT DISTINCT query_id, card_id FROM eval_results WHERE run_id = ?) p
            JOIN eval_queries q ON q.id = p.query_id AND q.retired = 0
            GROUP BY p.query_id""",
        (run_id,),
    ):
        out[r["query_id"]] = {"pooled": r["pooled"], "judged": r["judged"]}
    return out


def overview(conn: sqlite3.Connection) -> dict[str, Any]:
    """Grading progress against the latest run: totals, and one row per query in use."""
    run = latest_run(conn)
    done = progress(conn, run["id"]) if run else {}
    rows = []
    for q in queries(conn):
        p = done.get(q["id"])
        rows.append(
            {
                "id": q["id"],
                "query": q["text"],
                "graded": p["judged"] if p else 0,
                "pooled": p["pooled"] if p else 0,
                "state": "not ranked yet: start a run"
                if p is None
                else "done"
                if p["judged"] == p["pooled"]
                else "to grade",
            }
        )
    return {
        "run": run["id"] if run else None,
        "queries": len(rows),
        "queries_done": sum(r["state"] == "done" for r in rows),
        "pooled": sum(r["pooled"] for r in rows),
        "graded": sum(r["graded"] for r in rows),
        "next_query": next_to_judge(conn, run["id"]) if run else None,
        "rows": rows,
    }


def next_to_judge(
    conn: sqlite3.Connection, run_id: int, after: int | None = None
) -> int | None:
    """The next query (after `after`, wrapping around) that still has ungraded pooled cards."""
    todo = sorted(
        q for q, p in progress(conn, run_id).items() if p["judged"] < p["pooled"]
    )
    if not todo:
        return None
    return next((q for q in todo if after is None or q > after), todo[0])


# Below this many scored queries, metrics carry a warning: differences between
# strategies are then mostly differences between the few queries graded.
FEW_QUERIES = 25


def query_metrics(
    conn: sqlite3.Connection, run_id: int, k: int = 10, query_id: int | None = None
) -> list[dict[str, Any]]:
    """nDCG@k, recall@k and reciprocal rank of every strategy on every scored query:
    one in use, ranked in this run, with at least one graded card that is relevant."""
    run_row = conn.execute(
        "SELECT strategies FROM eval_runs WHERE id = ?", (run_id,)
    ).fetchone()
    if run_row is None:
        raise LookupError(f"no eval run {run_id}")
    grades: dict[int, dict[str, int]] = {}
    for (q, card), grade in judgments(conn, query_id).items():
        grades.setdefault(q, {})[card] = grade
    results: dict[int, dict[str, list[str]]] = {}
    for r in conn.execute(
        "SELECT strategy, query_id, card_id FROM eval_results WHERE run_id = ? ORDER BY rank",
        (run_id,),
    ):
        results.setdefault(r["query_id"], {}).setdefault(r["strategy"], []).append(
            r["card_id"]
        )
    out = []
    for query in queries(conn):
        graded, ranked_by = grades.get(query["id"], {}), results.get(query["id"])
        relevant = {c for c, g in graded.items() if g > 0}
        if not relevant or ranked_by is None:
            continue
        ideal = sorted(graded.values(), reverse=True)[:k]
        idcg = sum(g / math.log2(i + 2) for i, g in enumerate(ideal))
        for strategy in json.loads(run_row["strategies"]):
            ranked = ranked_by.get(strategy, [])[:k]
            gains = [graded.get(c, 0) for c in ranked]
            dcg = sum(g / math.log2(i + 2) for i, g in enumerate(gains))
            out.append(
                {
                    "query_id": query["id"],
                    "query": query["text"],
                    "strategy": strategy,
                    f"ndcg@{k}": dcg / idcg,
                    f"recall@{k}": len(relevant & set(ranked)) / len(relevant),
                    "rr": next(
                        (1 / (i + 1) for i, g in enumerate(gains) if g > 0), 0.0
                    ),
                    "top_k_judged": sum(c in graded for c in ranked)
                    / max(len(ranked), 1),
                }
            )
    return out


def basis(conn: sqlite3.Connection, run_id: int) -> dict[str, Any]:
    """How much grading a run's metrics rest on, and the same in words (`note`)."""
    done = progress(conn, run_id)
    scored = len({r["query_id"] for r in query_metrics(conn, run_id)})
    pooled = sum(p["pooled"] for p in done.values())
    graded = sum(p["judged"] for p in done.values())
    note = (
        f"Based on {scored} of {len(done)} queries (those with at least one relevant card"
        f" graded); {graded} of {pooled} pooled cards are graded."
    )
    few = scored < FEW_QUERIES
    if few:
        note += (
            " That is few: treat differences between strategies as hints, not results."
        )
    return {
        "queries_scored": scored,
        "queries_in_run": len(done),
        "cards_graded": graded,
        "cards_pooled": pooled,
        "few": few,
        "note": note,
    }


def metrics(conn: sqlite3.Connection, run_id: int, k: int = 10) -> list[dict[str, Any]]:
    """Per strategy, the mean over the scored queries (see `query_metrics`), best
    nDCG first. `queries` of `queries_in_run` says how many that is."""
    rows = query_metrics(conn, run_id, k)
    run_row = conn.execute(
        "SELECT strategies, coverage FROM eval_runs WHERE id = ?", (run_id,)
    ).fetchone()
    coverage = json.loads(run_row["coverage"] or "{}")
    in_run = len(progress(conn, run_id))
    out = []
    for strategy in json.loads(run_row["strategies"]):
        mine = [r for r in rows if r["strategy"] == strategy]
        n = len(mine)

        def mean(field: str, digits: int = 3, mine: list = mine) -> float | None:
            return (
                round(sum(r[field] for r in mine) / len(mine), digits) if mine else None
            )

        cov = coverage.get(strategy, {})
        out.append(
            {
                "strategy": strategy,
                "queries": n,
                "queries_in_run": in_run,
                f"recall@{k}": mean(f"recall@{k}"),
                "mrr": mean("rr"),
                f"ndcg@{k}": mean(f"ndcg@{k}"),
                "top_k_judged": mean("top_k_judged", 2),
                "cards_covered": cov.get("cards"),
                "cards_skipped": cov.get("skipped"),
                "error": cov.get("error"),
            }
        )
    return sorted(out, key=lambda m: -(m.get(f"ndcg@{k}") or 0))
