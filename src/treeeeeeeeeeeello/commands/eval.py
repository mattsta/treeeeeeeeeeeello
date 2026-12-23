"""Retrieval evaluation: queries, runs, grading, metrics."""

from __future__ import annotations

import sqlite3
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Annotated, Any

import typer
from rich.markup import escape

from .. import refs
from ..embedding.profiles import from_config as profiles_from
from ..markdown import unescape_trello
from ..models import ModelError
from ..store import Store
from .common import (
    REF_HELP,
    JsonOpt,
    console,
    embedding_profiles,
    emit,
    err,
    fail,
    open_readonly,
    state,
)

GRADES = ("0", "1", "2")
DESCRIPTION_SHOWN = 800  # characters of a card shown while grading

eval_app = typer.Typer(
    no_args_is_help=True,
    help="Retrieval evaluation: queries, strategy rankings, your judgments, metrics.",
)


@eval_app.command("seed")
def eval_seed() -> None:
    """Add the starter queries (themes that recur across the boards)."""
    from ..plugins import evaluation

    with Store(state.config().db_path) as store:
        added = evaluation.seed_queries(store.conn)
    console.print(f"{added} queries added")


@eval_app.command("run")
def eval_run(
    profile: Annotated[
        list[str] | None, typer.Option(help="Embedding profiles (default: all).")
    ] = None,
    template: Annotated[
        list[str] | None,
        typer.Option(help="Strategies (default: T0 T2 T3 T5 U-mean U-head U-max)."),
    ] = None,
    depth: int = 10,
) -> None:
    """Rank all cards per query under every strategy (profile × template + BM25) and store the top-k.
    Without any embedding profile configured, only BM25 is ranked."""
    from ..plugins import evaluation

    configured = profiles_from(state.config())[1]
    profiles = embedding_profiles(profile) if profile or configured else []
    with Store(state.config().db_path) as store:
        try:
            run_id = evaluation.run(
                store.conn,
                profiles,
                template or list(evaluation.DEFAULT_TEMPLATES),
                depth,
                progress=lambda m, *_: err.print(f"  {m}", markup=False),
            )
        except (ModelError, ValueError) as exc:
            fail(escape(str(exc)))
            return
    console.print(
        f"eval run {run_id} stored; grade results with `eval grade` or at /eval in the web UI, then `eval metrics`"
    )


RunOpt = Annotated[int | None, typer.Option(help="Eval run (default: latest).")]
QueryArg = Annotated[str, typer.Argument(help="Query number or exact text.")]


@contextmanager
def reporting() -> Iterator[None]:
    try:
        yield
    except (LookupError, ValueError) as exc:
        fail(escape(str(exc)))


def chosen_run(conn: sqlite3.Connection, run: int | None) -> int:
    from ..plugins import evaluation

    run_id = run or (evaluation.latest_run(conn) or {}).get("id")
    if not run_id:
        fail("no eval run yet; `eval run`")
    return int(run_id or 0)


@eval_app.command("add")
def eval_add(texts: list[str]) -> None:
    """Add queries you would actually search for. They are ranked by the next `eval run`;
    adding a retired query again brings it back."""
    from ..plugins import evaluation

    with reporting(), Store(state.config().db_path) as store:
        for text in texts:
            query_id = evaluation.add_query(store.conn, text)
            console.print(f"query {query_id}: {text.strip()}", markup=False)


@eval_app.command("queries")
def eval_queries(
    retired: Annotated[
        bool, typer.Option("--retired", help="List the retired queries instead.")
    ] = False,
    as_json: JsonOpt = False,
) -> None:
    """The queries, and how many of the cards pooled for each are graded."""
    from ..plugins import evaluation

    conn = open_readonly()
    if retired:
        rows = [
            {"id": q["id"], "query": q["text"], "graded": q["judged"]}
            for q in evaluation.queries(conn, retired=True)
        ]
        emit(rows, as_json, title="Retired queries")
        return
    found = evaluation.overview(conn)
    emit(
        found["rows"],
        as_json,
        title=f"Queries, against eval run {found['run'] or '(none yet)'}",
    )


@eval_app.command("progress")
def eval_progress(as_json: JsonOpt = False) -> None:
    """How far grading of the latest run is, and which query comes next."""
    from ..plugins import evaluation

    found = evaluation.overview(open_readonly())
    if not as_json:
        found.pop("rows")
    emit(found, as_json, title="Grading progress")


@eval_app.command("retire")
def eval_retire(query: QueryArg) -> None:
    """Leave a query out of new runs, grading and metrics; its grades are kept."""
    set_retired(query, True)


@eval_app.command("unretire")
def eval_unretire(query: QueryArg) -> None:
    """Use a retired query again."""
    set_retired(query, False)


def set_retired(query: str, retired: bool) -> None:
    from ..plugins import evaluation

    with reporting(), Store(state.config().db_path) as store:
        q = evaluation.find_query(store.conn, query)
        evaluation.retire_query(store.conn, q["id"], retired)
    console.print(
        f"query {q['id']} ({q['text']}) is {'retired' if retired else 'in use'}",
        markup=False,
    )


@eval_app.command("candidates")
def eval_candidates(
    query: QueryArg, run: RunOpt = None, as_json: JsonOpt = False
) -> None:
    """The cards to grade for a query, blind: in shuffled order, without saying which
    strategies found them. Grade them with `eval judge` or `eval grade`."""
    from ..plugins import evaluation

    conn = open_readonly()
    with reporting():
        q = evaluation.find_query(conn, query)
        rows = evaluation.candidates(conn, chosen_run(conn, run), q["id"])
    emit(
        rows,
        as_json,
        title=f"“{q['text']}”",
        columns=("ref", "name", "board", "list", "grade"),
    )


@eval_app.command("judge")
def eval_judge(
    query: QueryArg,
    card: Annotated[str, typer.Argument(help=REF_HELP)],
    grade: Annotated[int, typer.Argument(help="0 not, 1 partly, 2 relevant.")],
) -> None:
    """Record one grade. Grading a card again replaces its grade; both stay recorded."""
    from ..plugins import evaluation

    with reporting(), Store(state.config().db_path) as store:
        q = evaluation.find_query(store.conn, query)
        card_id = refs.resolve_one(store.conn, "card", card)
        evaluation.judge(store.conn, q["id"], card_id, grade)
    console.print(f"{card} is graded {grade} for “{q['text']}”", markup=False)


@eval_app.command("grade")
def eval_grade(
    query: Annotated[
        str | None,
        typer.Argument(help="Query number or exact text (default: all, in turn)."),
    ] = None,
    run: RunOpt = None,
) -> None:
    """Grade the pooled cards one key at a time, blind, as on the web's /eval page.

    0 not relevant, 1 partly, 2 relevant, s skip, b back, q quit. Every grade is saved
    at once, so you can stop at any time."""
    from ..plugins import evaluation

    if not sys.stdin.isatty():
        fail(
            "`eval grade` reads keys from a terminal; use `eval candidates` and `eval judge` in scripts"
        )
    with reporting(), Store(state.config().db_path) as store:
        run_id = chosen_run(store.conn, run)
        query_id = None
        if query is not None:
            q = evaluation.find_query(store.conn, query)
            if q["retired"]:
                fail(f"query {q['id']} is retired; `eval unretire {q['id']}` first")
            query_id = q["id"]
        items = evaluation.to_grade(store.conn, run_id, query_id)
        graded = grade_all(store.conn, items, typer.getchar)
    left = sum(i["grade"] is None for i in items)
    console.print(
        f"{graded} graded, {left} left"
        if items
        else "nothing left to grade for this run"
    )


def grade_all(
    conn: sqlite3.Connection, items: list[dict[str, Any]], read_key: Callable[[], str]
) -> int:
    """Show each card and act on one key per card; returns how many cards got a grade.
    `items` (see evaluation.to_grade) are updated with their grades."""
    from ..plugins import evaluation

    at, graded = 0, set()
    while at < len(items):
        item = items[at]
        console.rule(f"{at + 1} of {len(items)}")
        console.print(f"“{item['query']}”", style="bold", markup=False, highlight=False)
        console.print(f"\n{item['name']}", style="cyan", markup=False, highlight=False)
        console.print(
            f"{item['board'] or '?'} › {item['list'] or '?'} · {item['ref']}",
            style="dim",
            markup=False,
            highlight=False,
        )
        if text := unescape_trello(item["description"]).strip():
            shown = text[:DESCRIPTION_SHOWN]
            console.print(
                shown + ("…" if shown != text else ""), markup=False, highlight=False
            )
        now = f" (now {item['grade']})" if item["grade"] is not None else ""
        console.print(
            f"\n0 not · 1 partly · 2 relevant · s skip · b back · q quit{now}",
            style="dim",
            markup=False,
            highlight=False,
        )
        while True:
            try:
                key = read_key().lower()
            except KeyboardInterrupt, EOFError:
                key = "q"
            if key in GRADES:
                evaluation.judge(conn, item["query_id"], item["card_id"], int(key))
                item["grade"] = int(key)
                graded.add(at)
                at += 1
            elif key == "s":
                at += 1
            elif key == "b":
                at = max(at - 1, 0)
            elif key == "q":
                return len(graded)
            else:
                continue
            break
    return len(graded)


@eval_app.command("metrics")
def eval_metrics(
    run: RunOpt = None,
    by_query: Annotated[
        bool, typer.Option("--by-query", help="Every strategy on every graded query.")
    ] = False,
    query: Annotated[
        str | None, typer.Option(help="Only this query (number or exact text).")
    ] = None,
    as_json: JsonOpt = False,
) -> None:
    """Per-strategy recall@10, MRR, nDCG@10 from your judgments (unjudged = not relevant),
    and how many queries they rest on."""
    from ..plugins import evaluation

    conn = open_readonly()
    with reporting():
        run_id = chosen_run(conn, run)
        if by_query or query:
            query_id = evaluation.find_query(conn, query)["id"] if query else None
            rows = evaluation.query_metrics(conn, run_id, query_id=query_id)
            rows = [
                {k: round(v, 3) if isinstance(v, float) else v for k, v in r.items()}
                for r in rows
            ]
        else:
            rows = evaluation.metrics(conn, run_id)
        note = evaluation.basis(conn, run_id)["note"]
    emit(rows, as_json, title=f"Eval run {run_id}")
    err.print(note, markup=False, highlight=False)


def register(app: typer.Typer) -> None:
    app.add_typer(eval_app, name="eval")
