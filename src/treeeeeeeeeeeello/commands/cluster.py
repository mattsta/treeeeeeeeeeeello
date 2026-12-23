"""Topic clustering: measure settings on your cards."""

from __future__ import annotations

from typing import Annotated

import typer

from ..models import ModelError
from ..store import Store
from .common import (
    REF_HELP,
    JsonOpt,
    ProfilesArg,
    embedding_profiles,
    emit,
    err,
    fail,
    open_readonly,
    state,
)

cluster_app = typer.Typer(
    no_args_is_help=True,
    help="Topic clustering: measure settings on your cards (recorded).",
)


@cluster_app.command("sweep")
def cluster_sweep(
    profiles: ProfilesArg = None,
    template: Annotated[
        str,
        typer.Option(
            help="Card vectors: U-mean/md512c (content only, default), U-mean, U-head, T0–T5."
        ),
    ] = "U-mean/md512c",
    board: Annotated[
        list[str] | None, typer.Option(help=f"Board scope: {REF_HELP} (repeatable).")
    ] = None,
    subsamples: Annotated[
        int, typer.Option(help="80% subsamples per setting for the stability score.")
    ] = 3,
    top: Annotated[
        int, typer.Option(help="Rows to print per profile (all are recorded).")
    ] = 15,
    as_json: JsonOpt = False,
) -> None:
    """Run every clustering setting in the grid on the same card vectors; record and rank them.

    Shape (clusters, noise %, largest %), silhouette (cosine, clustered cards),
    NMI with Trello lists (weak external signal), stability (ARI vs 80%
    subsamples). Printed rows: HDBSCAN settings with noise ≤ 50%, most stable
    first; open /explore to read the clusters of any setting."""
    import time

    from ..plugins import sweep

    with Store(state.config().db_path) as store:
        for profile in embedding_profiles(profiles):
            started = time.perf_counter()
            try:
                result = sweep.sweep(
                    store.conn,
                    profile,
                    template,
                    board,
                    subsamples=subsamples,
                    progress=lambda m, *_: err.print(f"  {m}", end="\r"),
                )
            except (ModelError, ValueError, LookupError) as exc:
                fail(str(exc))
                return
            seconds = time.perf_counter() - started
            sweep_id = sweep.record(store.conn, result, board, subsamples, seconds)
            if as_json:
                emit({"id": sweep_id, **result}, True)
                continue
            rows = sorted(
                (
                    r
                    for r in result["rows"]
                    if r["method"] == "hdbscan" and r["noise_pct"] <= 50
                ),
                key=lambda r: -(r["stability"] or 0),
            )[:top]
            rows += [r for r in result["rows"] if r["method"] == "kmeans"]
            emit(
                [
                    {
                        k: r.get(k)
                        for k in (
                            "method",
                            "reducer",
                            "dims",
                            "min_cluster_size",
                            "min_samples",
                            "selection",
                            "k",
                            "clusters",
                            "noise_pct",
                            "largest_pct",
                            "median_size",
                            "silhouette",
                            "list_nmi",
                            "stability",
                        )
                    }
                    for r in rows
                ],
                False,
                title=f"Sweep #{sweep_id}: {profile.name} {template}, {result['cards']} cards,"
                f" {len(result['rows'])} settings, {seconds:.0f}s",
            )


@cluster_app.command("sweeps")
def cluster_sweeps(
    template: Annotated[
        str | None, typer.Option(help="Only sweeps of this card text.")
    ] = None,
    max_noise: Annotated[
        float,
        typer.Option(help="Keep settings leaving at most this % of cards unclustered."),
    ] = 35,
    max_largest: Annotated[
        float,
        typer.Option(help="…and whose largest cluster holds at most this % of cards."),
    ] = 15,
    top: Annotated[
        int, typer.Option(help="Settings per sweep, most stable first.")
    ] = 5,
    as_json: JsonOpt = False,
) -> None:
    """Newest recorded sweep per profile × card text: the most stable settings within the limits."""
    from ..plugins import sweep

    out = []
    for s in sweep.latest(open_readonly(), template):
        rows = sorted(
            (
                r
                for r in s["rows"]
                if r["noise_pct"] <= max_noise and r["largest_pct"] <= max_largest
            ),
            key=lambda r: -(r["stability"] or 0),
        )[:top]
        for r in rows:
            out.append(
                {
                    "sweep": s["id"],
                    "profile": s["profile"],
                    "template": s["template"],
                    "method": r["method"],
                    "reducer": r.get("reducer", "pca")
                    if r["method"] == "hdbscan"
                    else None,
                    **{
                        k: r.get(k)
                        for k in (
                            "dims",
                            "min_cluster_size",
                            "min_samples",
                            "selection",
                            "k",
                            "clusters",
                            "noise_pct",
                            "largest_pct",
                            "silhouette",
                            "list_nmi",
                            "stability",
                        )
                    },
                }
            )
    emit(
        out,
        as_json,
        title=f"Most stable settings with noise ≤ {max_noise}% and largest cluster ≤ {max_largest}%",
    )


def register(app: typer.Typer) -> None:
    app.add_typer(cluster_app, name="cluster")
