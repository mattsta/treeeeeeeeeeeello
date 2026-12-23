"""Retrieval evaluation: seed queries, run strategies, metrics."""

from __future__ import annotations

from typing import Annotated

import typer

from ..models import ModelError
from ..store import Store
from .common import (
    JsonOpt,
    console,
    embedding_profiles,
    emit,
    err,
    fail,
    open_readonly,
    state,
)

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
    """Rank all cards per query under every strategy (profile × template + BM25) and store the top-k."""
    from ..plugins import evaluation

    with Store(state.config().db_path) as store:
        try:
            run_id = evaluation.run(
                store.conn,
                embedding_profiles(profile),
                template or list(evaluation.DEFAULT_TEMPLATES),
                depth,
                progress=lambda m, *_: err.print(f"  {m}"),
            )
        except (ModelError, ValueError) as exc:
            fail(str(exc))
            return
    console.print(
        f"eval run {run_id} stored; judge results at /eval in the web UI, then `eval metrics`"
    )


@eval_app.command("metrics")
def eval_metrics(
    run: Annotated[int | None, typer.Option(help="Eval run (default: latest).")] = None,
    as_json: JsonOpt = False,
) -> None:
    """Per-strategy recall@10, MRR, nDCG@10 from your judgments (unjudged = not relevant)."""
    from ..plugins import evaluation

    conn = open_readonly()
    run_id = run or (evaluation.latest_run(conn) or {}).get("id")
    if not run_id:
        fail("no eval run yet; `eval run`")
        return
    emit(evaluation.metrics(conn, run_id), as_json, title=f"Eval run {run_id}")


def register(app: typer.Typer) -> None:
    app.add_typer(eval_app, name="eval")
