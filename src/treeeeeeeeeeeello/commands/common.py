"""What every command shares: global state, output, store access, option types."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from rich.text import Text

from .. import query
from ..client import TrelloClient
from ..config import AppConfig, ConfigError, load_config, load_credentials
from ..local import ensure_layer

console = Console()
err = Console(stderr=True)


class State:
    config_path: Path | None = None
    data_dir: Path | None = None
    env_file: Path = Path(".env")

    def config(self) -> AppConfig:
        return load_config(self.config_path, self.data_dir)


state = State()

JsonOpt = Annotated[bool, typer.Option("--json", help="Emit JSON instead of a table.")]

REF_HELP = "id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex)"
BoardOpt = Annotated[str | None, typer.Option(help=f"Board: {REF_HELP}.")]

ProfilesArg = Annotated[
    list[str] | None, typer.Argument(help="Profile names (default: all configured).")
]


def emit(
    data: Any,
    as_json: bool,
    title: str | None = None,
    columns: tuple[str, ...] | None = None,
) -> None:
    """JSON gets every field; tables show `columns` (default: all) for readability."""
    if as_json:
        # Plain stdout: rich would soft-wrap long strings and break piping to jq.
        print(json.dumps(data, default=str, indent=2, ensure_ascii=False))
        return
    if isinstance(data, dict):
        data = [{"field": k, "value": v} for k, v in data.items()]
    records = [{c: r.get(c) for c in columns} for r in data] if columns else data
    if not records:
        console.print("[dim](no rows)[/dim]")
        return
    table = Table(title=escape(title) if title else None, show_lines=False)
    for column in records[0]:
        table.add_column(str(column), overflow="fold")
    for record in records:  # plain text: rich would swallow "[models]" as markup
        table.add_row(*(Text("" if v is None else str(v)) for v in record.values()))
    console.print(table)


def fail(message: str) -> None:
    err.print(f"[red]error:[/red] {escape(message)}")
    raise typer.Exit(1)


def open_readonly() -> sqlite3.Connection:
    try:
        db_path = state.config().db_path
        if db_path.exists():
            ensure_layer(db_path)
        return query.connect_readonly(db_path)
    except (FileNotFoundError, ConfigError) as exc:
        fail(str(exc))
        raise


def client() -> TrelloClient:
    try:
        return TrelloClient(load_credentials(state.env_file))
    except ConfigError as exc:
        fail(str(exc))
        raise


DEFAULT_WEB_PORT = 8421


def known_ports() -> list[int]:
    """Ports this project's servers use by default: the web UI, every embedding profile
    and our own chat server."""
    from ..model_tools import known_ports as ports

    return ports(state.config(), DEFAULT_WEB_PORT)


def embedding_profiles(names: list[str] | None) -> list:
    from ..embedding.profiles import from_config

    _default, profiles = from_config(state.config())
    if not profiles:
        fail("no [embedding.profiles.*] configured in workspaces.config.toml")
    chosen = names or list(profiles)
    unknown = [n for n in chosen if n not in profiles]
    if unknown:
        fail(f"unknown profile(s) {unknown}; configured: {', '.join(profiles)}")
    return [profiles[n] for n in chosen]


@contextmanager
def managed_server(
    url: str | None, owner: str, data_dir: Path | None = None
) -> Iterator[tuple[str, int | None]]:
    """(url, pid) of the server a command should talk to: `url` as given, or a
    managed server started for this command on a free port and stopped after it
    (serving `data_dir` when given, e.g. a throwaway store)."""
    if url is not None:
        yield url, None
        return
    import socket
    import sys

    from .. import procs

    config = (
        state.config() if data_dir is None else load_config(state.config_path, data_dir)
    )
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    args = [sys.executable, "-m", "treeeeeeeeeeeello"]
    if state.config_path:
        args += ["--config", str(state.config_path)]
    args += ["--data-dir", str(config.data_dir.resolve()), "serve", "--port", str(port)]
    try:
        started = procs.spawn(
            f"web:{port}",
            "web",
            args,
            log_path=config.data_dir / "logs" / f"web-{port}.log",
            port=port,
            health_url=f"http://127.0.0.1:{port}/healthz",
            match="treeeeeeeeeeeello",
            data_dir=config.data_dir,
            owner=owner,
            wait_s=60,
        )
    except procs.ProcError as exc:
        fail(str(exc))
        return
    try:
        yield f"http://127.0.0.1:{port}", started.pid
    finally:
        procs.stop(started.name)


def parse_param(text: str) -> tuple[str, object]:
    """k=v where v is parsed as TOML when possible (numbers, lists, tables), else a string."""
    import tomllib

    key, _, raw = text.partition("=")
    if not key or not _:
        raise typer.BadParameter(f"expected key=value, got {text!r}")
    try:
        return key.strip(), tomllib.loads(f"v = {raw}")["v"]
    except tomllib.TOMLDecodeError:
        return key.strip(), raw
