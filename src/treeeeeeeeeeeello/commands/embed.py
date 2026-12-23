"""Local embedding models (llama.cpp): run, embed cards, inspect units, audit."""

from __future__ import annotations

from typing import Annotated

import typer

from .. import query, refs
from ..embedding.profiles import default_profile
from ..models import ModelError
from ..plugins import cards as plugin_cards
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
    from ..embedding import server

    data_dir = state.config().data_dir
    emit(
        [
            {
                "profile": p.name,
                "reference": p.reference,
                "port": p.port,
                "context": p.context,
                "pooling": p.pooling or "(model default)",
                "prompts": ", ".join(sorted(p.prompts)) or "none",
                "pid": server.running_pid(data_dir, p),
                "healthy": server.healthy(p),
                "model_file": p.gguf.name if p.gguf.exists() else f"MISSING {p.gguf}",
            }
            for p in embedding_profiles(None)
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
        str, typer.Option("--status", help="open | archived | all")
    ] = "open",
) -> None:
    """Pre-compute card embeddings (only new or changed text is sent; every call recorded)."""
    from ..plugins.vectors import Embedder

    profile = (
        embedding_profiles([profile_name])[0]
        if profile_name
        else default_profile(state.config())
    )
    if profile is None:
        fail("no default embedding profile; pass --profile")
        return
    with Store(state.config().db_path) as store:
        cards = plugin_cards.load(store.conn, boards=board, status=status_)
        before = (
            store.conn.execute("SELECT max(id) FROM model_calls").fetchone()[0] or 0
        )
        try:
            Embedder(
                profile, store.conn, progress=lambda m, *_: err.print(f"  {m}")
            ).embed_cards(cards, template, purpose)
        except (ModelError, ValueError) as exc:
            fail(str(exc))
            return
        calls = store.conn.execute(
            "SELECT count(*) FROM model_calls WHERE id > ?", (before,)
        ).fetchone()[0]
    console.print(
        f"{len(cards)} cards embedded with {profile.name} {template}/{purpose} ({calls} model calls)"
    )


@embed_app.command("templates")
def embed_templates(
    card: Annotated[
        str | None,
        typer.Option(help=f"Show a card's exact text under each template: {REF_HELP}."),
    ] = None,
) -> None:
    """Card text compositions (T0–T5), optionally rendered for one card exactly as embedded."""
    from ..plugins.vectors import TEMPLATES, card_context, compose

    if card is None:
        emit(
            [{"template": k, "composition": v} for k, v in TEMPLATES.items()],
            False,
            title="Templates",
        )
        return
    conn = open_readonly()
    card_id = refs.resolve_one(conn, "card", card)
    row = plugin_cards.load_by_ids(conn, [card_id])[0]
    ctx = card_context(conn, [card_id]).get(card_id)
    for key in TEMPLATES:
        console.rule(f"{key}: {TEMPLATES[key]}")
        print(compose(row, key, ctx))
    console.rule("Sub-document templates (see `embed units --card`)")
    from ..plugins.subdocs import POOLED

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
    conn = open_readonly()
    where, params = ["1 = 1"], []
    if profile_name:
        where.append("profile = ?")
        params.append(profile_name)
    if card is None:
        emit(
            query.rows(
                conn,
                "SELECT profile, chunker, kind, COUNT(*) AS units, COUNT(DISTINCT source_id) AS sources,"
                " COUNT(DISTINCT card_id) AS cards, MAX(of_n) AS max_chunks, MAX(tokens) AS max_tokens,"
                f" CAST(AVG(tokens) AS INTEGER) AS avg_tokens FROM units WHERE {' AND '.join(where)}"
                " GROUP BY profile, chunker, kind ORDER BY profile, chunker, kind",
                params,
            ),
            as_json,
            title="Sub-documents per kind",
        )
        return
    card_id = refs.resolve_one(conn, "card", card)
    rows = query.rows(
        conn,
        "SELECT profile, chunker, unit_key, kind, idx, of_n, char_start, char_end, tokens, text"
        f" FROM units WHERE card_id = ? AND {' AND '.join(where)}"
        " ORDER BY profile, chunker, kind = 'head' DESC, kind, source_id, idx",
        [card_id, *params],
    )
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
        int, typer.Option(help="Real text units to compare per purpose.")
    ] = 24,
    threshold: Annotated[
        float, typer.Option(help="Minimum cosine between runtime and reference.")
    ] = 0.99,
    as_json: JsonOpt = False,
) -> None:
    """Does each profile work? Prompts match the model's published config, llama.cpp vectors
    match the reference implementation on real card text, and the longest unit fits."""
    from ..embedding import reference, server
    from ..embedding.audit import audit_profile

    config = state.config()
    conn = open_readonly()
    report = []
    with Store(config.db_path) as store:
        for profile in embedding_profiles(profiles):
            try:
                server.start(config.data_dir, profile)
                report.append(
                    audit_profile(
                        store.conn,
                        conn,
                        config.data_dir,
                        profile,
                        sample,
                        threshold,
                        progress=lambda m, *_: err.print(f"  {m}"),
                    )
                )
            except (server.ServerError, reference.ReferenceError, ModelError) as exc:
                report.append(
                    {
                        "profile": profile.name,
                        "verdict": "FAIL",
                        "error": str(exc)[:500],
                    }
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
