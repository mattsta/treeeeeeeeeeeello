"""Analysis plugins: list, run, runs, results."""

from __future__ import annotations

from typing import Annotated

import typer

from .. import chat
from ..embedding.profiles import default_profile
from ..models import ModelError
from ..plugins import cards as plugin_cards
from ..plugins import runner as plugin_runner
from ..plugins.base import PluginError
from ..store import Store
from .common import (
    REF_HELP,
    JsonOpt,
    emit,
    err,
    fail,
    open_readonly,
    parse_param,
    state,
)

plugins_app = typer.Typer(
    no_args_is_help=True,
    help="Analysis plugins: run them and inspect recorded results.",
)


@plugins_app.command("list")
def plugins_list(as_json: JsonOpt = False) -> None:
    """Available plugins (built-in and installed via entry points)."""
    emit(
        [
            {
                "name": p.name,
                "version": p.version,
                "kind": p.kind,
                "description": p.description,
                "params": ", ".join(p.params_schema().get("properties", {})),
            }
            for p in plugin_runner.registry().values()
        ],
        as_json,
        title="Plugins",
    )


@plugins_app.command("run")
def plugins_run(
    name: str,
    param: Annotated[
        list[str] | None,
        typer.Option("--param", "-p", help="key=value (TOML value), repeatable."),
    ] = None,
    board: Annotated[
        list[str] | None, typer.Option(help=f"Board scope: {REF_HELP} (repeatable).")
    ] = None,
    status_: Annotated[
        str, typer.Option("--status", help="open | archived | all")
    ] = "open",
    limit: int = 25,
    as_json: JsonOpt = False,
) -> None:
    """Run one plugin over cards in scope; the run and its results are recorded."""
    with Store(state.config().db_path) as store:
        try:
            plugin = plugin_runner.get(name)
            params = dict(parse_param(p) for p in param or [])
            cards = plugin_cards.load(store.conn, boards=board, status=status_)
            run_id, _ = plugin_runner.run(
                store.conn,
                plugin,
                params,
                cards,
                {"boards": board, "status": status_},
                embedding=default_profile(state.config()),
                chat=chat.from_config(state.config(), state.env_file),
                progress=lambda m, *_: err.print(f"  {m}"),
            )
        except (PluginError, ModelError, LookupError, ValueError) as exc:
            fail(str(exc))
            return
        rows = plugin_runner.results(store.conn, run_id, limit)
    emit(
        rows,
        as_json,
        title=f"{name} · run {run_id} · {len(cards)} cards in scope",
        columns=("value", "ref", "board", "name", "reason"),
    )


@plugins_app.command("runs")
def plugins_runs(limit: int = 30, as_json: JsonOpt = False) -> None:
    """Recorded plugin runs with provenance (input snapshot, params)."""
    emit(
        plugin_runner.runs(open_readonly(), limit),
        as_json,
        title="Plugin runs",
        columns=(
            "id",
            "plugin",
            "version",
            "status",
            "cards_in",
            "rows_out",
            "input_seq",
            "input_op",
            "build_id",
            "started_at",
            "params",
        ),
    )


@plugins_app.command("results")
def plugins_results(
    run_id: int, limit: int | None = None, as_json: JsonOpt = False
) -> None:
    """Results of one recorded run."""
    emit(
        plugin_runner.results(open_readonly(), run_id, limit),
        as_json,
        title=f"Run {run_id}",
    )


def register(app: typer.Typer) -> None:
    app.add_typer(plugins_app, name="plugins")
