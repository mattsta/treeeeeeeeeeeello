"""Operator actions from the terminal: the same registry as the /ops page."""

from __future__ import annotations

from typing import Annotated

import typer

from .common import JsonOpt, emit, err, fail, state

ops_app = typer.Typer(
    no_args_is_help=True,
    help="Operator actions (the buttons on the /ops page): list and run them.",
)


def register(app: typer.Typer) -> None:
    app.add_typer(ops_app, name="ops")


def _context():
    from ..operations import OperationContext

    return OperationContext(state.config(), state.env_file)


@ops_app.command("list")
def ops_list(as_json: JsonOpt = False) -> None:
    """Every operator action available with this config."""
    from .. import operations

    emit(
        [
            {"name": o.name, "group": o.group, "description": o.description}
            for o in operations.operations(_context()).values()
        ],
        as_json,
        title="Operator actions",
    )


@ops_app.command("run")
def ops_run(
    name: str,
    yes: Annotated[
        bool, typer.Option("--yes", "-y", help="Don't ask for confirmation.")
    ] = False,
    as_json: JsonOpt = False,
) -> None:
    """Run one operator action here and show its result (exit 1 if it fails)."""
    from .. import operations

    ctx = _context()
    try:
        operation = operations.get(ctx, name)
    except LookupError as exc:
        fail(f"{exc}; see `ops list`")
        return
    if operation.confirm and not yes:
        typer.confirm(operation.confirm, abort=True, err=True)
    try:
        result = operation.run(ctx, lambda message, *_: err.print(f"  {message}"))
    except (RuntimeError, LookupError, ValueError, OSError) as exc:
        fail(str(exc))
        return
    rows = result.get("checks") if not as_json else None
    emit(rows or result, as_json, title=operation.title)
    if result.get("status") == "fail":
        raise typer.Exit(1)
