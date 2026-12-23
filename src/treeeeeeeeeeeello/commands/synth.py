"""Synthetic workspaces: define, edit, build, show, pin, retire; curate snapshot boards."""

from __future__ import annotations

import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.markup import escape

from .. import chat, refs
from ..embedding.profiles import default_profile
from ..embedding.profiles import from_config as profiles_from
from ..models import ModelError
from ..plugins import curation
from ..plugins import synthetic as plugin_synthetic
from ..plugins.base import PluginError
from ..store import Store
from .common import (
    REF_HELP,
    JsonOpt,
    console,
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
topic_app = typer.Typer(
    no_args_is_help=True,
    help="Curate a snapshot board: rename, merge and split topics, move cards.",
)
synth_app.add_typer(topic_app, name="topic")

YesOpt = Annotated[
    bool, typer.Option("--yes", "-y", help="Don't ask for confirmation.")
]


@contextmanager
def reporting() -> Iterator[None]:
    """What can go wrong with a board, shown as an error instead of a traceback."""
    try:
        yield
    except (LookupError, ValueError, ModelError, OSError) as exc:
        fail(escape(str(exc)))


@contextmanager
def reading() -> Iterator[sqlite3.Connection]:
    with reporting():
        yield open_readonly()


@contextmanager
def changing() -> Iterator[sqlite3.Connection]:
    with reporting(), Store(state.config().db_path) as store:
        yield store.conn


def warn_stale(name: str, verdict: dict[str, Any]) -> None:
    err.print(
        f"this is the last build ({verdict['why']}); `synth build {name!r}` updates it",
        markup=False,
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
    with changing() as conn:
        definition_id = plugin_synthetic.define(conn, name, file.read_text())
    console.print(
        f"defined {name!r} (definition {definition_id}); build it with `synth build {name!r}`",
        markup=False,
    )


@synth_app.command("seed")
def synth_seed() -> None:
    """Define the starter synthetic workspaces (only if none exist yet)."""
    with changing() as conn:
        seeded = plugin_synthetic.seed_starters(conn)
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
def synth_list(
    retired: Annotated[
        bool, typer.Option("--retired", help="List the retired boards instead.")
    ] = False,
    as_json: JsonOpt = False,
) -> None:
    """Synthetic workspaces and their latest build."""
    emit(
        plugin_synthetic.definitions(open_readonly(), retired=retired),
        as_json,
        title="Retired synthetic workspaces" if retired else "Synthetic workspaces",
        columns=("name", "created_at", "build_id", "built_at", "cards_placed"),
    )


@synth_app.command("build")
def synth_build(name: str) -> None:
    """Run the definition's plugins and append a fresh set of placements."""
    with changing() as conn:
        build_id = build_board(conn, name)
        build = plugin_synthetic.latest_build(conn, name) or {}
    console.print(
        f"built {name!r}: build {build_id}, {build['cards_placed']} of {build['cards_in']} cards placed",
        markup=False,
    )


def build_board(conn: sqlite3.Connection, name: str) -> int:
    config = state.config()
    return plugin_synthetic.build(
        conn,
        name,
        embedding=default_profile(config),
        chat=chat.from_config(config, state.env_file),
        profiles=profiles_from(config)[1],
        progress=lambda m, *_: err.print(f"  {m}", markup=False),
    )


@synth_app.command("show")
def synth_show(name: str, as_json: JsonOpt = False) -> None:
    """The latest build's lists and cards, each with the reason it was placed. Pinned
    cards are marked with the column the rules chose."""
    with reading() as conn:
        verdict = plugin_synthetic.freshness(conn, name)
        build = plugin_synthetic.latest_build(conn, name)
        if build is None:
            fail(f"{name!r} has not been built; run `synth build {name!r}`")
            return
        rows = plugin_synthetic.placements(conn, build["id"])
    if verdict["stale"]:
        warn_stale(name, verdict)
    if not as_json:
        for r in rows:
            r["pinned"] = (
                f"📌 rules: {r['pinned_from']}" if r["pinned_from"] is not None else ""
            )
    emit(
        rows,
        as_json,
        title=f"{name} · build {build['id']} · {build['built_at']}",
        columns=(
            "list_name",
            "pos",
            "pinned",
            "ref",
            "board",
            "name",
            "score",
            "reason",
        ),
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
    with changing() as conn:
        card_id = refs.resolve_one(conn, "card", card)
        pinned = plugin_synthetic.pin(conn, name, card_id, column, "cli")
    console.print(
        f"{card} is pinned to {pinned!r}"
        if pinned
        else f"{card} is where the rules put it",
        markup=False,
    )


@synth_app.command("unpin")
def synth_unpin(
    name: str,
    cards: Annotated[list[str] | None, typer.Argument(help=REF_HELP)] = None,
    every: Annotated[
        bool, typer.Option("--all", help="Take every pin of the board off.")
    ] = False,
    yes: YesOpt = False,
) -> None:
    """Take pins off cards, including pins the board can't show (`synth pins` lists them)."""
    if every == bool(cards):
        fail("name the cards to unpin, or use --all")
    with changing() as conn:
        found = plugin_synthetic.pinned(conn, name)
        if every:
            if not found:
                console.print(f"{name!r} has no pins")
                return
            if not yes:
                typer.confirm(
                    f"Take all {len(found)} pins off {name!r}?", abort=True, err=True
                )
            chosen = None
        else:
            # A pinned card may be gone from the mirror, so look among the pins first.
            known = {p[key]: p["card_id"] for p in found for key in ("ref", "card_id")}
            chosen = [
                known.get(c) or refs.resolve_one(conn, "card", c) for c in cards or []
            ]
        removed = plugin_synthetic.unpin(conn, name, chosen, "cli")
    console.print(f"{len(removed)} pin(s) taken off {name!r}", markup=False)


@synth_app.command("pins")
def synth_pins(name: str, as_json: JsonOpt = False) -> None:
    """Every pin of a board: its column, what the rules chose, who pinned it and when,
    and why a pin has no effect (e.g. the rules no longer select the card)."""
    with reading() as conn:
        rows = plugin_synthetic.pinned(conn, name)
    emit(
        rows,
        as_json,
        title=f"Pins on {name}",
        columns=("ref", "card", "column", "rules_column", "actor", "at", "note"),
    )


# --- definitions and their versions -------------------------------------------------


@synth_app.command("toml")
def synth_toml(
    name: str,
    version: Annotated[
        int | None, typer.Option(help="An earlier version (see `synth history`).")
    ] = None,
    as_json: JsonOpt = False,
) -> None:
    """Print a board's definition, ready for `synth define -f`."""
    with reading() as conn:
        found = plugin_synthetic.definition(conn, name, version)
    if as_json:
        emit(found, True)
    else:
        print(found["toml"], end="")


@synth_app.command("edit")
def synth_edit(name: str) -> None:
    """Open a board's definition in $VISUAL or $EDITOR; it is checked before it is saved
    as a new version. A name that doesn't exist yet starts from the example."""
    with changing() as conn:
        try:
            current = plugin_synthetic.latest(conn, name)
            base, text = current["id"], current["toml"]
        except plugin_synthetic.UnknownBoard:
            base, text = None, plugin_synthetic.EXAMPLE
        draft = Path(tempfile.mkdtemp(prefix="synth-edit-")) / "definition.toml"
        draft.write_text(text)
        while True:
            open_editor(draft)
            edited = draft.read_text()
            if edited == text:
                shutil.rmtree(draft.parent)
                console.print("nothing changed")
                return
            try:
                version = plugin_synthetic.save_edit(conn, name, edited, base)
                break
            except PluginError as exc:
                err.print(f"not saved: {exc}", markup=False)
                kept = f"your text is kept in {draft}"
                if not sys.stdin.isatty():
                    fail(escape(kept))
                if isinstance(exc, plugin_synthetic.Conflict):
                    base = plugin_synthetic.latest(conn, name)["id"]
                    question = (
                        "Look at your text again, then save it over that version?"
                        " (That version stays in the history.)"
                    )
                else:
                    question = "Edit it again?"
                if not typer.confirm(question, default=True):
                    fail(escape(kept))
        shutil.rmtree(draft.parent)
    console.print(
        f"saved {name!r} (version {version}); build it with `synth build {name!r}`",
        markup=False,
    )


def open_editor(file: Path) -> None:
    editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
    try:
        subprocess.run([*shlex.split(editor), str(file)], check=True)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        fail(escape(f"the editor {editor!r} failed: {exc}; your text is in {file}"))


@synth_app.command("history")
def synth_history(name: str, as_json: JsonOpt = False) -> None:
    """Every version of a board, newest first, with what it changed in words."""
    with reading() as conn:
        plugin_synthetic.latest(conn, name)
        rows = curation.history(conn, name)
    if not as_json:
        rows = [
            {"version": h["id"], "at": h["at"], "changes": "\n".join(h["changes"])}
            for h in rows
        ]
    emit(rows, as_json, title=f"History of {name}")


@synth_app.command("diff")
def synth_diff(
    name: str,
    old: Annotated[
        int | None, typer.Argument(help="Version (default: the one before NEW).")
    ] = None,
    new: Annotated[
        int | None, typer.Argument(help="Version (default: the current one).")
    ] = None,
    as_json: JsonOpt = False,
) -> None:
    """What changed between two versions of a board's definition (default: the last change)."""
    with reading() as conn:
        text = plugin_synthetic.diff(conn, name, old, new)
    if as_json:
        emit({"name": name, "diff": text}, True)
    else:
        print(text or "no difference")


@synth_app.command("restore")
def synth_restore(
    name: str,
    version: Annotated[int, typer.Argument(help="Version from `synth history`.")],
) -> None:
    """Go back to an earlier version. It is stored as a new version, so this can be undone."""
    with changing() as conn:
        plugin_synthetic.latest(conn, name)
        now = curation.restore(conn, name, version)
    console.print(f"{name!r} is as in version {version} (now {now})", markup=False)


@synth_app.command("retire")
def synth_retire(name: str) -> None:
    """Hide a board from every list. Everything about it is kept; `synth unretire` brings it back."""
    with changing() as conn:
        changed = plugin_synthetic.retire(conn, name)
    console.print(
        f"{name!r} is {'now' if changed else 'already'} retired", markup=False
    )


@synth_app.command("unretire")
def synth_unretire(name: str) -> None:
    """Bring a retired board back to the lists."""
    with changing() as conn:
        changed = plugin_synthetic.retire(conn, name, False)
    console.print(
        f"{name!r} is {'back in the lists' if changed else 'not retired'}", markup=False
    )


# --- snapshot boards ----------------------------------------------------------------


@topic_app.command("list")
def topic_list(name: str, as_json: JsonOpt = False) -> None:
    """The topics of a snapshot board, with the cards in each."""
    with reading() as conn:
        rows = curation.topics(conn, name)
    if not as_json:
        rows = [
            {
                "topic": t["name"],
                "size": len(t["cards"]),
                "cards": "\n".join(f"{c['ref']}  {c['name']}" for c in t["cards"]),
            }
            for t in rows
        ]
    emit(rows, as_json, title=f"Topics of {name}")


def curate(board: str, op: str, done: str, **args: Any) -> None:
    with changing() as conn:
        for key in ("card", "cards"):
            if key in args:
                found = [
                    refs.resolve_one(conn, "card", c)
                    for c in ([args[key]] if key == "card" else args[key])
                ]
                args[key] = found[0] if key == "card" else found
        version = curation.apply(conn, board, op, **args)
    console.print(f"{done} (version {version})", markup=False)


@topic_app.command("rename")
def topic_rename(name: str, topic: str, new_name: str) -> None:
    """Give a topic another name."""
    curate(
        name,
        "rename",
        f"renamed {topic!r} to {new_name!r}",
        group=topic,
        name=new_name,
    )


@topic_app.command("merge")
def topic_merge(name: str, topic: str, into: str) -> None:
    """Move every card of TOPIC into another topic; TOPIC disappears."""
    curate(name, "merge", f"merged {topic!r} into {into!r}", group=topic, into=into)


@topic_app.command("split")
def topic_split(
    name: str,
    new_topic: str,
    cards: Annotated[list[str], typer.Argument(help=REF_HELP)],
) -> None:
    """Start a new topic with these cards, taken out of the topics they are in."""
    curate(
        name,
        "split",
        f"{len(cards)} card(s) are now in {new_topic!r}",
        cards=cards,
        name=new_topic,
    )


@topic_app.command("move")
def topic_move(
    name: str,
    card: Annotated[str, typer.Argument(help=REF_HELP)],
    topic: Annotated[
        str | None,
        typer.Argument(help="An existing topic (omit to take it out of every topic)."),
    ] = None,
    position: Annotated[
        int | None, typer.Option(help="Place in the topic, from 1 (default: last).")
    ] = None,
) -> None:
    """Move a card to another topic of a snapshot board, or out of every topic."""
    curate(
        name,
        "move",
        f"moved {card} to {topic!r}" if topic else f"{card} is in no topic",
        card=card,
        to=topic or curation.NEW_SINCE,
        index=None if position is None else position - 1,
        existing=True,
    )


@synth_app.command("compare")
def synth_compare(
    name: str,
    embed: Annotated[
        bool,
        typer.Option(
            "--embed",
            help="First compute missing vectors of new cards (may start the embedding server).",
        ),
    ] = False,
    as_json: JsonOpt = False,
) -> None:
    """A snapshot board against its cards now: what left, what is active, and for each
    new card the nearest topics from stored vectors (a suggestion, never a placement)."""
    if embed:
        with changing() as conn:
            curation.embed_missing(
                conn,
                name,
                profiles_from(state.config())[1],
                progress=lambda m, *_: err.print(f"  {m}", markup=False),
            )
    with reading() as conn:
        result = curation.compare(conn, name)
        verdict = plugin_synthetic.freshness(conn, name)
    if verdict["stale"]:
        warn_stale(name, verdict)
    if as_json:
        emit(result, True)
        return
    names = result["names"]
    emit(
        [
            {
                "topic": t["name"],
                "in snapshot": t["cards"],
                "still here": t["here"],
                "gone": "\n".join(names.get(c) or c for c in t["gone"]),
                "active since": len(t["active"]),
                "new, nearest": len(t["joining"]),
            }
            for t in result["topics"]
        ],
        False,
        title=f"{name}: snapshot of {result['taken_at'] or 'unknown date'} against now",
    )
    if result["new"]:
        emit(
            [
                {
                    "ref": n["ref"],
                    "card": n["name"],
                    "where": f"{n['board']} › {n['list']}",
                    "nearest topics": ", ".join(
                        f"{s['topic']} {s['similarity']}" for s in n["suggest"]
                    )
                    or "no vector yet",
                }
                for n in result["new"]
            ],
            False,
            title="New since the snapshot",
        )
    if result["without_vector"]:
        err.print(
            f"{len(result['without_vector'])} new card(s) have no stored vector; --embed computes them"
        )


def register(app: typer.Typer) -> None:
    app.add_typer(synth_app, name="synth")
