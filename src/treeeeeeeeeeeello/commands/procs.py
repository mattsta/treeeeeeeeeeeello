"""Managed processes: list, stop, logs, and the memory they compete for."""

from __future__ import annotations

from typing import Annotated

import typer

from .common import (
    JsonOpt,
    console,
    emit,
    fail,
    state,
)

procs_app = typer.Typer(
    no_args_is_help=True,
    help="Managed processes (web and model servers): list, stop, logs, memory.",
)


def human_uptime(seconds: int) -> str:
    from ..timespan import breakdown

    return breakdown(seconds)


@procs_app.command("list")
def procs_list(as_json: JsonOpt = False) -> None:
    """Every process this project started (any data dir), and unregistered ones of ours."""
    from .. import model_tools, procs

    rows, strays = procs.summary(model_tools.known_ports(state.config()))
    if as_json:
        emit({"registered": rows, "orphans": strays}, True)
        return
    emit(
        [
            {
                **r,
                "uptime": human_uptime(r["uptime_s"]),
                "owner": r["owner"] + (" (gone)" if r["owner_gone"] else ""),
            }
            for r in rows
        ],
        False,
        title=f"Managed processes ({procs.registry_dir()})",
        columns=(
            "name",
            "pid",
            "port",
            "owner",
            "healthy",
            "uptime",
            "data_dir",
            "log",
        ),
    )
    if strays:
        emit(
            strays,
            False,
            title="Orphans: ours by the look of them, but unregistered "
            "(`procs stop --orphans` to stop them)",
        )


@procs_app.command("stop")
def procs_stop(
    names: Annotated[
        list[str] | None,
        typer.Argument(help="Process names from `procs list` (e.g. web:8421)."),
    ] = None,
    all_: Annotated[
        bool, typer.Option("--all", help="Stop every registered process.")
    ] = False,
    owner: Annotated[
        str | None, typer.Option(help="Stop everything this owner started.")
    ] = None,
    owner_gone: Annotated[
        bool,
        typer.Option("--owner-gone", help="Stop processes whose owner has exited."),
    ] = False,
    orphans: Annotated[
        bool,
        typer.Option("--orphans", help="Also stop unregistered listeners of ours."),
    ] = False,
) -> None:
    """Stop managed processes (SIGTERM to the process group, SIGKILL after 10 s)."""
    from .. import model_tools, procs

    chosen = procs.choose(names or (), everything=all_, owner=owner, gone=owner_gone)
    unknown = sorted(set(names or ()) - {p.name for p in chosen})
    if not (chosen or orphans or unknown):
        fail(
            "nothing chosen: name processes, or use --all / --owner / --owner-gone / --orphans"
        )
    for name in unknown:
        console.print(f"{name}: not running")
    for name in procs.stop_many(chosen):
        console.print(f"{name}: stopped")
    if orphans:
        for port, pid, cmd in procs.stop_orphans(
            model_tools.known_ports(state.config())
        ):
            console.print(f"orphan pid {pid} on port {port}: stopped ({cmd[:80]})")


@procs_app.command("logs")
def procs_logs(
    name: str,
    lines: Annotated[int, typer.Option("-n", help="Lines from the end.")] = 40,
) -> None:
    """The last lines of a managed process's log."""
    from .. import procs

    proc = procs.get(name)
    if proc is None:
        fail(f"{name}: not running (see `procs list`)")
        return
    if not proc.log:
        fail(f"{name}: has no log file")
        return
    console.print(f"[dim]{proc.log}[/dim]")
    print(proc.log_tail(lines))


@procs_app.command("memory")
def procs_memory(as_json: JsonOpt = False) -> None:
    """Available memory and every model server on this machine, as the memory guard sees them."""
    from .. import resources

    now = resources.overview()
    if as_json:
        emit(now, True)
        return
    servers = now.pop("model_servers")
    emit(now, False, title="Memory (GB)")
    emit(servers, False, title="Model servers (whoever started them)")


def register(app: typer.Typer) -> None:
    app.add_typer(procs_app, name="procs")
