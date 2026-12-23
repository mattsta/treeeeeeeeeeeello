"""Local embedding models (llama.cpp): run, embed cards, inspect units, audit."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from .. import refs
from ..embedding.profiles import default_profile
from ..models import ModelError
from ..store import Store
from .common import (
    REF_HELP,
    JsonOpt,
    ProfilesArg,
    console,
    embedding_profiles,
    emit,
    err,
    fail,
    open_readonly,
    state,
)

embed_app = typer.Typer(
    no_args_is_help=True,
    help="Local embedding models: run them (llama.cpp) and audit that they work.",
)


@embed_app.command("serve")
def embed_serve(
    profiles: ProfilesArg = None,
    server_arg: Annotated[
        list[str] | None,
        typer.Option(
            help="Extra llama-server flag for this start (repeatable; for experiments; permanent ones go in the profile's server_args)."
        ),
    ] = None,
) -> None:
    """Start llama-server for each profile (idempotent; waits until healthy)."""
    from ..embedding import server

    for profile in embedding_profiles(profiles):
        try:
            pid = server.start(
                state.config().data_dir, profile, extra=tuple(server_arg or ())
            )
        except server.ServerError as exc:
            fail(str(exc))
            return
        console.print(f"{profile.name}: pid {pid} at {profile.base_url}")


@embed_app.command("stop")
def embed_stop(profiles: ProfilesArg = None) -> None:
    """Stop llama-server processes started by `embed serve`."""
    from ..embedding import server

    for profile in embedding_profiles(profiles):
        console.print(
            f"{profile.name}: {'stopped' if server.stop(state.config().data_dir, profile) else 'not running'}"
        )


@embed_app.command("status")
def embed_status(as_json: JsonOpt = False) -> None:
    """Configured embedding profiles and whether their servers are up."""
    from ..embedding import tools

    if not (rows := tools.status(state.config())):
        fail("no [embedding.profiles.*] configured in workspaces.config.toml")
    emit(
        [
            {
                "profile": r["profile"],
                "reference": r["reference"],
                "port": r["port"],
                "context": r["context"],
                "pooling": r["pooling"] or "(model default)",
                "prompts": ", ".join(sorted(r["prompts"])) or "none",
                "pid": r["pid"],
                "healthy": r["healthy"],
                "model_file": Path(r["model_file"]).name
                if r["present"]
                else f"MISSING {r['model_file']}",
            }
            for r in rows
        ],
        as_json,
        title="Embedding profiles",
    )


@embed_app.command("cards")
def embed_cards(
    profile_name: Annotated[
        str | None,
        typer.Option("--profile", help="Profile (default: [embedding] default)."),
    ] = None,
    template: Annotated[
        str,
        typer.Option(
            help="Card text T0–T5, or sub-documents U-mean / U-head / U-mean/md / U-mean/md512c (see `embed templates`)."
        ),
    ] = "T3",
    purpose: Annotated[str, typer.Option(help="document | clustering")] = "document",
    board: Annotated[
        list[str] | None, typer.Option(help=f"Board scope: {REF_HELP} (repeatable).")
    ] = None,
    status_: Annotated[
        str, typer.Option("--status", help="open | archived | closed-board | all")
    ] = "open",
    skip_long: Annotated[
        bool,
        typer.Option(
            help="Leave out cards whose text exceeds the model's context instead of failing."
        ),
    ] = False,
    as_json: JsonOpt = False,
) -> None:
    """Pre-compute card embeddings (only new or changed text is sent; every call recorded)."""
    from ..embedding import tools

    profile = (
        embedding_profiles([profile_name])[0]
        if profile_name
        else default_profile(state.config())
    )
    if profile is None:
        fail("no default embedding profile; pass --profile")
        return
    try:
        with Store(state.config().db_path) as store:
            done = tools.embed_cards(
                store.conn,
                profile,
                template,
                purpose,
                boards=board,
                status=status_,
                skip_long=skip_long,
                progress=lambda m, *_: err.print(f"  {m}"),
            )
    except (ModelError, LookupError, ValueError) as exc:
        fail(str(exc))
        return
    if as_json:
        emit(done, True)
        return
    console.print(
        f"{done['cards']} cards embedded with {profile.name} {template}/{purpose} ({done['calls']} model calls)"
    )
    if done["too_long"]:
        console.print(
            f"{len(done['too_long'])} left out, longer than {profile.context} tokens: "
            + ", ".join(f"{t['card']} ({t['tokens']})" for t in done["too_long"][:10])
        )


@embed_app.command("coverage")
def embed_coverage(
    board: Annotated[
        list[str] | None, typer.Option(help=f"Board scope: {REF_HELP} (repeatable).")
    ] = None,
    status_: Annotated[
        str, typer.Option("--status", help="open | archived | closed-board | all")
    ] = "open",
    as_json: JsonOpt = False,
) -> None:
    """How many cards have a vector of their current text, per profile and template;
    `embed cards` brings the stale and missing ones up to date."""
    from ..embedding import tools

    try:
        rows = tools.coverage(open_readonly(), embedding_profiles(None), board, status_)
    except (LookupError, ValueError) as exc:
        fail(str(exc))
        return
    emit(rows, as_json, title="Cards with current vectors")


@embed_app.command("templates")
def embed_templates(
    card: Annotated[
        str | None,
        typer.Option(help=f"Show a card's exact text under each template: {REF_HELP}."),
    ] = None,
    as_json: JsonOpt = False,
) -> None:
    """Card text compositions (T0–T5), optionally rendered for one card exactly as embedded."""
    from ..embedding import tools
    from ..plugins.subdocs import POOLED
    from ..plugins.vectors import TEMPLATES

    if card is None:
        emit(
            [{"template": k, "composition": v} for k, v in TEMPLATES.items()],
            as_json,
            title="Templates",
        )
        return
    conn = open_readonly()
    card_id = refs.resolve_one(conn, "card", card)
    texts = tools.card_templates(conn, card_id)
    if as_json:
        emit(texts, True)
        return
    for t in texts:
        console.rule(f"{t['template']}: {t['composition']}")
        print(t["text"])
    console.rule("Sub-document templates (see `embed units --card`)")
    for key, text in POOLED.items():
        print(f"{key}: {text}")


@embed_app.command("units")
def embed_units(
    card: Annotated[
        str | None,
        typer.Option(help=f"One card's sub-documents with exact text: {REF_HELP}."),
    ] = None,
    profile_name: Annotated[
        str | None, typer.Option("--profile", help="Profile (default: all).")
    ] = None,
    as_json: JsonOpt = False,
) -> None:
    """Sub-documents: per-kind totals, or one card's chunks with spans, tokens and text."""
    from ..embedding import tools

    conn = open_readonly()
    if card is None:
        emit(
            tools.unit_totals(conn, profile_name),
            as_json,
            title="Sub-documents per kind",
        )
        return
    rows = tools.card_units(conn, refs.resolve_one(conn, "card", card), profile_name)
    if as_json:
        emit(rows, True)
        return
    for r in rows:
        console.rule(
            f"{r['profile']} {r['chunker']} · {r['unit_key']} · chunk {r['idx'] + 1}/{r['of_n']}"
            f" · chars {r['char_start']}–{r['char_end']} · {r['tokens']} tokens"
        )
        print(r["text"])


@embed_app.command("audit")
def embed_audit(
    profiles: ProfilesArg = None,
    sample: Annotated[
        int, typer.Option(min=2, help="Real text units to compare per purpose.")
    ] = 24,
    threshold: Annotated[
        float, typer.Option(help="Minimum cosine between runtime and reference.")
    ] = 0.99,
    as_json: JsonOpt = False,
) -> None:
    """Does each profile work? Prompts match the model's published config, llama.cpp vectors
    match the reference implementation on real card text, and the longest unit fits."""
    from ..embedding import tools

    config = state.config()
    with Store(config.db_path) as store:
        report = tools.audit(
            store.conn,
            open_readonly(),
            config.data_dir,
            embedding_profiles(profiles),
            sample,
            threshold,
            progress=lambda m, *_: err.print(f"  {m}"),
        )
    emit(
        report,
        as_json,
        title="Embedding audit",
        columns=(
            "profile",
            "verdict",
            "prompts",
            "query_min_cosine",
            "document_min_cosine",
            "longest_unit_tokens",
            "context",
            "error",
        ),
    )
    if any(r["verdict"] != "PASS" for r in report):
        raise typer.Exit(1)


def register(app: typer.Typer) -> None:
    app.add_typer(embed_app, name="embed")
