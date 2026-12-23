"""Topic clustering: measure settings on your cards, see the clusters, save them as a board."""

from __future__ import annotations

from typing import Annotated, Any

import typer
from rich.markup import escape

from .. import refs
from ..models import ModelError
from ..plugins import synthetic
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
    help="Topic clustering: measure settings on your cards, see the clusters, save them.",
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


@cluster_app.command("map")
def cluster_map(
    profile: Annotated[
        str | None,
        typer.Option(help="Embedding profile (default: the configured one)."),
    ] = None,
    template: Annotated[
        str, typer.Option(help="Card vectors, as for `cluster sweep`.")
    ] = "U-mean/md512c",
    board: Annotated[
        list[str] | None, typer.Option(help=f"Board scope: {REF_HELP} (repeatable).")
    ] = None,
    method: Annotated[str, typer.Option(help="hdbscan | kmeans")] = "hdbscan",
    min_cluster_size: Annotated[
        int, typer.Option(help="hdbscan: smallest group you would call a topic.")
    ] = 15,
    min_samples: Annotated[
        int,
        typer.Option(
            help="hdbscan: lower = fewer cards left out; 0 = library default."
        ),
    ] = 1,
    selection: Annotated[str, typer.Option(help="hdbscan: eom | leaf")] = "eom",
    epsilon: Annotated[
        float, typer.Option(help="hdbscan: merge clusters closer than this.")
    ] = 0.0,
    reducer: Annotated[str, typer.Option(help="hdbscan: umap | pca")] = "umap",
    dims: Annotated[
        int, typer.Option(help="hdbscan: dimensions after reducing (0: all).")
    ] = 16,
    k: Annotated[int, typer.Option(help="kmeans: number of clusters.")] = 8,
    points: Annotated[str, typer.Option(help="cards | subdocs")] = "cards",
    embed: Annotated[
        bool,
        typer.Option(
            "--embed",
            help="First compute missing vectors (may start the embedding server).",
        ),
    ] = False,
    save: Annotated[
        str | None, typer.Option(help="Save this clustering as a board with this name.")
    ] = None,
    mode: Annotated[
        str,
        typer.Option(
            "--as",
            help="With --save: snapshot (exactly these clusters) | live (re-clusters as cards change).",
        ),
    ] = "snapshot",
    as_json: JsonOpt = False,
) -> None:
    """What /explore shows for these settings: clusters with sizes, terms and typical
    cards, from stored vectors. --save turns it into a synthetic board."""
    from ..embedding.profiles import default_profile
    from ..plugins import explore

    chosen = (
        embedding_profiles([profile])[0] if profile else default_profile(state.config())
    )
    if chosen is None:
        fail("choose an embedding profile with --profile")
        return
    writes = embed or save is not None
    conn = Store(state.config().db_path).conn if writes else open_readonly()
    try:
        params = {
            "template": template,
            "boards": [refs.resolve_one(conn, "board", b) for b in board or []] or None,
            "method": method,
            "min_cluster_size": min_cluster_size,
            "min_samples": min_samples or None,
            "selection": selection,
            "epsilon": epsilon,
            "dims": dims,
            "reducer": reducer,
            "k": k,
        }
        result = explore.explore(
            conn,
            chosen,
            can_embed=embed,
            points=points,
            progress=lambda m, *_: err.print(f"  {m}", markup=False),
            **params,
        )
        url = explore.view_url(chosen.name, params, points=points)
        show_map(result, as_json, url)
        if save is not None:
            explore.save_board(conn, mode, save, chosen.name, params, result, url)
            if mode == "snapshot":  # no model needed: ready to look at right away
                synthetic.build(conn, save, profiles={chosen.name: chosen})
    except (ModelError, ValueError, LookupError) as exc:
        fail(escape(str(exc)))
    finally:
        conn.close()
    if save is not None:
        err.print(
            f"saved {mode} board {save!r}; "
            + (
                f"see `synth show {save!r}`"
                if mode == "snapshot"
                else f"build it with `synth build {save!r}`, or open it in the web UI"
            ),
            markup=False,
        )


def show_map(result: dict[str, Any], as_json: bool, url: str) -> None:
    if as_json:
        emit({**result, "url": url}, True)
        return
    emit(
        [
            {
                "cluster": c["name"],
                "size": c["size"],
                "cohesion": c.get("cohesion"),
                "terms": ", ".join(t for t, _ in c["terms"][:6]),
                "typical cards": "\n".join(e["name"] for e in c.get("exemplars", [])),
                "mostly from": ", ".join(
                    f"{b['name']} {b['share']:.0%}" for b in c["boards"][:2]
                ),
            }
            for c in result["clusters"]
        ],
        False,
        title=f"{len(result['points'])} points of {result['cards']} cards",
    )
    if result["missing"]:
        err.print(
            f"{result['missing']} of {result['cards']} cards have no stored vector for these"
            " settings and are left out; --embed computes them",
            markup=False,
        )
    err.print(f"in the web UI: {url}", markup=False, soft_wrap=True)


def register(app: typer.Typer) -> None:
    app.add_typer(cluster_app, name="cluster")
