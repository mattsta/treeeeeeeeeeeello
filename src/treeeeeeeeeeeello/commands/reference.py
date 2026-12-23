"""The generated command and address reference (docs/REFERENCE.md)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from .common import console, fail

FILE = Path("docs/REFERENCE.md")


def reference(
    write: Annotated[
        bool, typer.Option("--write", help="Rewrite docs/REFERENCE.md.")
    ] = False,
    check: Annotated[
        bool,
        typer.Option("--check", help="Exit 1 if docs/REFERENCE.md is out of date."),
    ] = False,
) -> None:
    """Every command and web address, as Markdown (for people working on this project)."""
    from .. import reference as ref

    text = ref.build()
    if write:
        FILE.write_text(text)
        console.print(f"wrote {FILE}")
    elif check:
        if not FILE.exists() or FILE.read_text() != text:
            fail(f"{FILE} is out of date; run `treeeeeeeeeeeello reference --write`")
        console.print(f"{FILE} is up to date")
    else:
        print(text, end="")


def register(app: typer.Typer) -> None:
    app.command("reference")(reference)
