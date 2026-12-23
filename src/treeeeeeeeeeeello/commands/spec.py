"""Browse the saved Trello OpenAPI spec."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import httpx
import typer

from .. import spec
from .common import (
    JsonOpt,
    console,
    emit,
    fail,
)

spec_app = typer.Typer(
    no_args_is_help=True,
    help="Browse the Trello API description in ./priv/.",
)

SpecOpt = Annotated[
    Path | None,
    typer.Option("--spec", help="OpenAPI JSON (default: newest in ./priv/)."),
]


def _load(spec_file: Path | None) -> dict:
    try:
        return spec.load_spec(spec.find_spec(spec_file))
    except (OSError, ValueError) as exc:
        fail(str(exc))
        raise


@spec_app.command("download")
def spec_download() -> None:
    """Fetch the newest API description, used instead of the included one."""
    try:
        console.print(f"saved {spec.download()}")
    except (OSError, ValueError, httpx.HTTPError) as exc:
        fail(str(exc))


@spec_app.command("paths")
def spec_paths(
    contains: Annotated[str | None, typer.Argument()] = None,
    spec_file: SpecOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """GET endpoints, optionally filtered by substring."""
    emit(spec.paths(_load(spec_file), contains), as_json, title="Endpoints")


@spec_app.command("params")
def spec_params(path: str, spec_file: SpecOpt = None, as_json: JsonOpt = False) -> None:
    """Query/path parameters of a GET endpoint."""
    try:
        emit(spec.parameters(_load(spec_file), path), as_json, title=path)
    except KeyError as exc:
        fail(str(exc))


@spec_app.command("schema")
def spec_schema(
    name: Annotated[str | None, typer.Argument()] = None,
    spec_file: SpecOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """List object schemas, or the fields of one (e.g. Card, Board, Action)."""
    doc = _load(spec_file)
    if name is None:
        emit([{"schema": n} for n in spec.schema_names(doc)], as_json, title="Schemas")
        return
    if name not in spec.schema_names(doc):
        fail(f"no schema {name!r}; `spec schema` lists them")
    emit(spec.schema_fields(doc, name), as_json, title=name)


def register(app: typer.Typer) -> None:
    app.add_typer(spec_app, name="spec")
