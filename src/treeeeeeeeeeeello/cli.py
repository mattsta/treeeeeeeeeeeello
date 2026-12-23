"""`treeeeeeeeeeeello` command line: assembles the commands in commands/ into one app."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from .commands import (
    backups,
    chat,
    cluster,
    demo,
    embed,
    eval,
    interchange,
    jobs,
    local,
    models,
    ops,
    plugins,
    procs,
    read,
    reference,
    report,
    serve,
    setup,
    spec,
    storage,
    store,
    sync,
    synth,
)
from .commands.common import state

app = typer.Typer(
    no_args_is_help=True,
    help="Read-only Trello mirror: sync, audit, and query locally.",
)


@app.callback()
def main(
    config: Annotated[
        Path | None,
        typer.Option(help="Workspaces TOML (default: ./workspaces.config.toml)."),
    ] = None,
    data_dir: Annotated[
        Path | None, typer.Option(help="Where the SQLite store and attachments live.")
    ] = None,
    env_file: Annotated[Path, typer.Option(help="KEY=value credentials file.")] = Path(
        ".env"
    ),
) -> None:
    state.config_path = config
    state.data_dir = data_dir
    state.env_file = env_file


# --help lists commands first, then sub-apps, each in this order.
for group in (
    setup,
    demo,
    sync,
    store,
    storage,
    backups,
    read,
    report,
    serve,
    reference,
    spec,
    local,
    plugins,
    synth,
    chat,
    models,
    embed,
    eval,
    cluster,
    interchange,
    ops,
    jobs,
    procs,
):
    group.register(app)
