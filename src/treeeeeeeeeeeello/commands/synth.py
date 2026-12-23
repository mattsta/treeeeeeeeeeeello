"""Synthetic workspaces: define, seed, example, list, build, show, pin."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from .. import chat, refs
from ..embedding.profiles import default_profile
from ..models import ModelError
from ..plugins import synthetic as plugin_synthetic
from ..plugins.base import PluginError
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

synth_app = typer.Typer(
    no_args_is_help=True,
    help="Synthetic workspaces: rule-defined boards over the mirror.",
)


@synth_app.command("define")
def synth_define(
    name: str,
    file: Annotated[
        Path,
        typer.Option("--file", "-f", help="TOML definition (see `synth example`)."),
    ],
) -> None:
    """Create or update (append a new version of) a synthetic workspace definition."""
    with Store(state.config().db_path) as store:
        try:
            definition_id = plugin_synthetic.define(store.conn, name, file.read_text())
        except (PluginError, OSError) as exc:
            fail(str(exc))
            return
    console.print(
        f"defined {name!r} (definition {definition_id}); build it with `synth build {name!r}`"
    )


@synth_app.command("seed")
def synth_seed() -> None:
    """Define the starter synthetic workspaces (only if none exist yet)."""
    with Store(state.config().db_path) as store:
        seeded = plugin_synthetic.seed_starters(store.conn)
    console.print(
        "seeded: " + ", ".join(seeded)
        if seeded
        else "synthetic workspaces already exist; nothing seeded"
    )


@synth_app.command("example")
def synth_example() -> None:
    """Print an annotated example definition."""
    print(plugin_synthetic.EXAMPLE, end="")


@synth_app.command("list")
def synth_list(as_json: JsonOpt = False) -> None:
    """Synthetic workspaces and their latest build."""
    emit(
        plugin_synthetic.definitions(open_readonly()),
        as_json,
        title="Synthetic workspaces",
        columns=("name", "created_at", "build_id", "built_at", "cards_placed"),
    )


@synth_app.command("build")
def synth_build(name: str) -> None:
    """Run the definition's plugins and append a fresh set of placements."""
    with Store(state.config().db_path) as store:
        try:
            build_id = plugin_synthetic.build(
                store.conn,
                name,
                embedding=default_profile(state.config()),
                chat=chat.from_config(state.config(), state.env_file),
                profiles={p.name: p for p in embedding_profiles(None)},
                progress=lambda m, *_: err.print(f"  {m}"),
            )
        except (PluginError, ModelError, LookupError, ValueError) as exc:
            fail(str(exc))
            return
        build = plugin_synthetic.latest_build(store.conn, name)
    console.print(
        f"built {name!r}: build {build_id}, {build['cards_placed']} of {build['cards_in']} cards placed"
    )


@synth_app.command("show")
def synth_show(name: str, as_json: JsonOpt = False) -> None:
    """The latest build's lists and cards, each with the reason it was placed."""
    conn = open_readonly()
    build = plugin_synthetic.latest_build(conn, name)
    if build is None:
        fail(f"{name!r} has not been built; run `synth build {name!r}`")
        return
    emit(
        plugin_synthetic.placements(conn, build["id"]),
        as_json,
        title=f"{name} · build {build['id']} · {build['built_at']}",
        columns=("list_name", "pos", "ref", "board", "name", "score", "reason"),
    )


@synth_app.command("pin")
def synth_pin(
    name: str,
    card: Annotated[str, typer.Argument(help=REF_HELP)],
    column: Annotated[
        str | None, typer.Argument(help="Column to pin it to (omit to unpin).")
    ] = None,
) -> None:
    """Pin a card to a column of a rule-defined board (kept across rebuilds; your real
    boards don't change), or unpin it by leaving the column out."""
    with Store(state.config().db_path) as store:
        try:
            card_id = refs.resolve_one(store.conn, "card", card)
            pinned = plugin_synthetic.pin(store.conn, name, card_id, column, "cli")
        except (LookupError, ValueError) as exc:
            fail(str(exc))
            return
    console.print(
        f"{card} is pinned to {pinned!r}"
        if pinned
        else f"{card} is where the rules put it"
    )


def register(app: typer.Typer) -> None:
    app.add_typer(synth_app, name="synth")
