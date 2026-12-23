"""A made-up colony on the Moon, to try everything without your own data."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Annotated

import typer

from .common import console, err, fail, state


def demo(
    directory: Annotated[Path, typer.Argument(help="A new data dir for it.")] = Path(
        "data/demo"
    ),
    check: Annotated[
        bool, typer.Option("--check", help="Only check the demo's own files.")
    ] = False,
) -> None:
    """Make a demo store: three boards of a small moon colony, busy as of today, with
    history, boards made by rules, pins and local edits. Your own store is not touched."""
    from .. import demo as colony

    if check:
        if found := colony.problems():
            for problem in found:
                err.print(f"  {problem}", markup=False)
            fail(f"{len(found)} problem(s) in the demo's files")
        console.print("the demo's files are complete and consistent")
        return
    config = replace(state.config(), data_dir=directory)
    try:
        made = colony.build(
            config,
            env_file=state.env_file,
            progress=lambda message, *_: err.print(f"  {message}"),
        )
    except (ValueError, OSError) as exc:
        fail(str(exc))
        return
    console.print(f"{made['cards']} cards on {made['boards']} boards in {directory}")
    console.print(f"now: uv run treeeeeeeeeeeello --data-dir {directory} serve")


def register(app: typer.Typer) -> None:
    app.command("demo")(demo)
