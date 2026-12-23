"""`treeeeeeeeeeeello` command line: ingestion, audit, and query surfaces."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.table import Table

from . import attachments, chat, query, refs, spec
from .client import TrelloClient, TrelloError, authorize_url
from .config import AppConfig, ConfigError, load_api_key, load_config, load_credentials
from .embedding.profiles import default_profile
from .local import LocalError, LocalLayer
from .models import ModelError
from .models import call_detail as model_call_detail
from .models import calls as model_calls
from .plugins import cards as plugin_cards
from .plugins import runner as plugin_runner
from .plugins import synthetic as plugin_synthetic
from .plugins.base import PluginError
from .store import SchemaOutdated, Store, SyncBusy
from .sync import WorkspaceSync

app = typer.Typer(
    no_args_is_help=True,
    help="Read-only Trello mirror: sync, audit, and query locally.",
)
spec_app = typer.Typer(
    no_args_is_help=True, help="Browse the saved Trello OpenAPI spec in ./priv/."
)
app.add_typer(spec_app, name="spec")
local_app = typer.Typer(
    no_args_is_help=True,
    help="Local edits layered over the mirror (never sent to Trello).",
)
app.add_typer(local_app, name="local")
plugins_app = typer.Typer(
    no_args_is_help=True,
    help="Analysis plugins: run them and inspect recorded results.",
)
app.add_typer(plugins_app, name="plugins")
synth_app = typer.Typer(
    no_args_is_help=True,
    help="Synthetic workspaces: rule-defined boards over the mirror.",
)
app.add_typer(synth_app, name="synth")
models_app = typer.Typer(
    no_args_is_help=True,
    help="Model endpoint: check it, and inspect every recorded request and response.",
)
app.add_typer(models_app, name="models")
embed_app = typer.Typer(
    no_args_is_help=True,
    help="Local embedding models: run them (llama.cpp) and audit that they work.",
)
app.add_typer(embed_app, name="embed")
eval_app = typer.Typer(
    no_args_is_help=True,
    help="Retrieval evaluation: queries, strategy rankings, your judgments, metrics.",
)
app.add_typer(eval_app, name="eval")
cluster_app = typer.Typer(
    no_args_is_help=True,
    help="Topic clustering: measure settings on your cards (recorded).",
)
app.add_typer(cluster_app, name="cluster")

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
    table = Table(title=title, show_lines=False)
    for column in records[0]:
        table.add_column(str(column), overflow="fold")
    for record in records:
        table.add_row(*("" if v is None else str(v) for v in record.values()))
    console.print(table)


def fail(message: str) -> None:
    err.print(f"[red]error:[/red] {message}")
    raise typer.Exit(1)


def open_readonly() -> sqlite3.Connection:
    try:
        return query.connect_readonly(state.config().db_path)
    except (FileNotFoundError, ConfigError) as exc:
        fail(str(exc))
        raise


def client() -> TrelloClient:
    try:
        return TrelloClient(load_credentials(state.env_file))
    except ConfigError as exc:
        fail(str(exc))
        raise


# --- credentials & discovery ------------------------------------------------


@app.command("auth-url")
def auth_url_cmd(
    expiration: Annotated[
        str, typer.Option(help="1hour, 1day, 30days, or never.")
    ] = "never",
) -> None:
    """Print the URL that grants a read-only token for API_KEY."""
    try:
        console.print(
            authorize_url(load_api_key(state.env_file), expiration=expiration)
        )
    except ConfigError as exc:
        fail(str(exc))


@app.command()
def whoami(as_json: JsonOpt = False) -> None:
    """Verify credentials and show the member they belong to."""
    try:
        creds = load_credentials(state.env_file)
    except ConfigError as exc:
        fail(str(exc))
        return
    with TrelloClient(creds) as trello:
        try:
            me = trello.me()
        except TrelloError as exc:
            fail(f"{exc}\nCredentials used: {creds.redacted()}")
            return
    emit(
        {
            "id": me["id"],
            "username": me["username"],
            "full_name": me.get("fullName"),
            "workspaces": len(me.get("idOrganizations") or []),
            "token_from": creds.token_source,
        },
        as_json,
    )


@app.command()
def workspaces(as_json: JsonOpt = False) -> None:
    """List Trello workspaces this token can read (use `name` in your config)."""
    with client() as trello:
        orgs = trello.my_organizations()
    emit(
        [
            {
                "id": o["id"],
                "name": o["name"],
                "display_name": o.get("displayName"),
                "url": o.get("url"),
            }
            for o in orgs
        ],
        as_json,
        title="Workspaces",
    )


# --- ingestion ----------------------------------------------------------------


@app.command("fetch-all")
def fetch_all(
    workspace: Annotated[
        list[str] | None,
        typer.Option(
            help="Workspace name from the config file (repeatable; default: all configured)."
        ),
    ] = None,
    full: Annotated[
        bool,
        typer.Option(help="Refetch every board and all actions, ignoring cursors."),
    ] = False,
    board: Annotated[
        list[str] | None,
        typer.Option(help="Limit to board id/shortLink/name (repeatable)."),
    ] = None,
    attachments: Annotated[
        bool | None,
        typer.Option(
            "--attachments/--no-attachments",
            help="Download uploaded attachment files (default: from config).",
        ),
    ] = None,
    as_json: JsonOpt = False,
) -> None:
    """Sync workspaces into the local store (incremental unless --full)."""
    try:
        config = state.config()
        selected = [
            config.workspace(name) for name in (workspace or sorted(config.workspaces))
        ]
    except ConfigError as exc:
        fail(str(exc))
        return
    if not selected:
        fail(
            "no workspaces configured; copy workspaces.config.example.toml to workspaces.config.toml and list yours"
        )
    summaries = []
    with client() as trello, Store(config.db_path) as store:
        for ws in selected:
            err.print(f"[bold]{ws.name}[/bold] ({ws.organization})")
            sync = WorkspaceSync(
                trello, store, config, ws, progress=lambda m, *_: err.print(f"  {m}")
            )
            try:
                report = sync.run(
                    full=full,
                    board_selectors=tuple(board or ()),
                    download_attachments=attachments,
                )
            except (TrelloError, SyncBusy) as exc:
                fail(f"{ws.name}: {exc}")
                return
            summary = {
                "workspace": ws.name,
                **{k: v for k, v in vars(report).items() if k != "boards_skipped"},
            }
            summary["boards_skipped"] = len(report.boards_skipped)
            summaries.append(summary)
    emit(summaries[0] if len(summaries) == 1 else summaries, as_json, title="Sync")


app.command("sync", help="Alias for fetch-all.")(fetch_all)


@app.command()
def backup(
    dest: Annotated[
        Path,
        typer.Argument(
            help="Target data dir (e.g. data/sandbox); usable with --data-dir."
        ),
    ],
    attachments: Annotated[bool, typer.Option("--attachments/--no-attachments")] = True,
) -> None:
    """Consistent copy of the local store (and attachment files) into another data dir."""
    from .store import backup_to

    config = state.config()
    if dest.resolve() == config.data_dir.resolve():
        fail("destination is the live data dir")
    target, copied = backup_to(
        config.db_path, config.attachments_dir if attachments else None, dest
    )
    err.print(f"backed up {config.db_path} → {target} ({copied} attachment files)")


@app.command()
def rebuild() -> None:
    """Regenerate current-state tables from the append-only ledger."""
    with Store(state.config().db_path) as store:
        applied = store.rebuild()
    console.print(f"rebuilt current state from {applied} object heads")


# --- audit & observability ------------------------------------------------------


@app.command()
def doctor(
    deep: Annotated[
        bool,
        typer.Option(
            "--deep", help="Full integrity_check instead of quick_check (slower)."
        ),
    ] = False,
    as_json: JsonOpt = False,
) -> None:
    """Check the installation: store, local edits, sync, disk, processes, models (exit 1 if anything fails)."""
    from . import doctor as doc

    checks = doc.run(
        state.config(), deep=deep, ports=known_ports(), env_file=state.env_file
    )
    worst = doc.worst(checks)
    if as_json:
        emit({"status": worst, "checks": doc.as_dicts(checks)}, True)
    else:
        marks = {
            "ok": "[green]  ok[/green]",
            "info": "[cyan]info[/cyan]",
            "warn": "[yellow]warn[/yellow]",
            "fail": "[red]FAIL[/red]",
        }
        for c in checks:
            console.print(
                f"{marks[c.status]}  {c.name}: {c.detail}"
                + (f"\n      → {c.fix}" if c.fix else "")
            )
        console.print(f"\noverall: {marks[worst]}")
    if worst == "fail":
        raise typer.Exit(1)


@app.command()
def status(as_json: JsonOpt = False) -> None:
    """Object counts, recent sync runs, and per-board sync cursors."""
    info = query.status(open_readonly())
    if as_json:
        emit(info, True)
        return
    emit(
        [{"table": k, "rows": v} for k, v in info["counts"].items()],
        False,
        title="Local store",
    )
    emit(info["last_runs"], False, title="Recent sync runs")
    emit(info["boards"], False, title="Board cursors")


@app.command("attachments")
def attachments_cmd(
    missing: Annotated[
        bool, typer.Option("--missing", help="Only files not stored locally.")
    ] = False,
    as_json: JsonOpt = False,
) -> None:
    """Uploaded attachments and whether each file is stored locally (stored / missing / failed)."""
    result = attachments.inventory(open_readonly(), missing_only=missing)
    emit(
        result,
        as_json,
        title=f"Attachments ({len(result)})",
        columns=(
            "state",
            "board",
            "card",
            "name",
            "bytes",
            "downloaded_at",
            "errors",
            "last_error",
        ),
    )


@app.command()
def calls(
    run: Annotated[
        int | None, typer.Option(help="Sync run id (default: latest).")
    ] = None,
    limit: int = 50,
    as_json: JsonOpt = False,
) -> None:
    """API calls made by a sync run, with rate-limit headroom per call."""
    emit(query.api_calls(open_readonly(), run, limit), as_json, title="API calls")


@app.command()
def history(
    kind: Annotated[
        str,
        typer.Argument(
            help="board, list, card, label, checklist, custom_field, action, ..."
        ),
    ],
    ref: Annotated[
        str,
        typer.Argument(help="Id; for board/list/card/label/member any ref form works."),
    ],
    as_json: JsonOpt = False,
) -> None:
    """Every recorded version of one object and which fields changed."""
    conn = open_readonly()
    try:
        object_id = refs.resolve_one(conn, kind, ref) if kind in refs.ENTITIES else ref
    except LookupError as exc:
        fail(str(exc))
        return
    emit(query.history(conn, kind, object_id), as_json, title=f"{kind} {object_id}")


# --- reading -----------------------------------------------------------------

REF_HELP = "id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex)"
BoardOpt = Annotated[str | None, typer.Option(help=f"Board: {REF_HELP}.")]


@app.command()
def boards(
    all_: Annotated[bool, typer.Option("--all", help="Include closed boards.")] = False,
    as_json: JsonOpt = False,
) -> None:
    """Boards in the local store."""
    emit(
        query.boards(open_readonly(), include_closed=all_),
        as_json,
        title="Boards",
        columns=(
            "ref",
            "name",
            "lists",
            "open_cards",
            "archived_cards",
            "date_last_activity",
        ),
    )


@app.command()
def lists(
    board: BoardOpt = None,
    all_: Annotated[
        bool, typer.Option("--all", help="Include archived lists.")
    ] = False,
    as_json: JsonOpt = False,
) -> None:
    """Lists in board order (all boards unless --board)."""
    try:
        emit(
            query.lists(open_readonly(), board, include_closed=all_),
            as_json,
            title="Lists",
        )
    except LookupError as exc:
        fail(str(exc))


@app.command()
def cards(
    board: BoardOpt = None,
    list_: Annotated[
        str | None, typer.Option("--list", help=f"List: {REF_HELP}. Scoped by --board.")
    ] = None,
    label: Annotated[
        str | None, typer.Option(help="Label name, color, or id. Scoped by --board.")
    ] = None,
    member: Annotated[
        str | None, typer.Option(help="Member username, full name, or id.")
    ] = None,
    search: Annotated[
        str | None, typer.Option(help="Substring of name or description.")
    ] = None,
    status_: Annotated[
        str,
        typer.Option("--status", help="open | archived | all | overdue | due-complete"),
    ] = "open",
    limit: int | None = None,
    as_json: JsonOpt = False,
) -> None:
    """Cards matching every given filter. The `ref` column feeds `card <ref>`."""
    try:
        result = query.cards(
            open_readonly(), board, list_, label, member, search, status_, limit
        )
    except (LookupError, ValueError) as exc:
        fail(str(exc))
        return
    emit(
        result,
        as_json,
        title=f"Cards ({len(result)})",
        columns=(
            "ref",
            "board",
            "list",
            "name",
            "labels",
            "due",
            "checklist",
            "comments",
        ),
    )


@app.command()
def search(
    q: Annotated[
        str,
        typer.Argument(
            help="Text or any ref form (shortLink, id, id suffix, URL, name)."
        ),
    ],
    limit: int = 25,
    semantic: Annotated[
        bool,
        typer.Option(
            "--semantic", help="Search by meaning with every embedding model."
        ),
    ] = False,
    template: Annotated[
        str, typer.Option(help="Card text template for --semantic (T0–T5).")
    ] = "T3",
    as_json: JsonOpt = False,
) -> None:
    """Search cards, boards, attachment file names, and comments at once (or by meaning with --semantic)."""
    if semantic:
        from .plugins import semantic as semantic_search

        with Store(state.config().db_path) as store:
            result = semantic_search.search(
                store.conn, embedding_profiles(None), q, template, k=min(limit, 25)
            )
        if as_json:
            emit(result, True)
            return
        for name, hits in result["profiles"].items():
            emit(
                [
                    {
                        "sim": h["similarity"],
                        "agree": f"{h['agreement']}/{len(result['profiles'])}",
                        "ref": h["card"].get("short_link"),
                        "board": h["card"].get("board"),
                        "name": h["card"].get("name"),
                    }
                    for h in hits
                ],
                False,
                title=f"{name} ({template}) · query call #{result['query_calls'].get(name)}",
            )
        for name, error in result["errors"].items():
            err.print(f"[red]{name}:[/red] {error}")
        return
    found = query.search(open_readonly(), q, limit)
    if as_json:
        emit(found, True)
        return
    if found["exact"]:
        console.print(
            f"exact {found['exact']['kind']} match: [bold]{found['exact']['id']}[/bold]"
        )
    for key, columns in (
        ("boards", ("ref", "name")),
        ("cards", ("ref", "board", "list", "name")),
        ("attachments", ("card_ref", "board", "card", "name", "stored")),
        ("comments", ("card_ref", "board", "card", "username", "text")),
    ):
        if found[key]:
            emit(found[key], False, title=key.title(), columns=columns)
    if not any(found[k] for k in ("boards", "cards", "attachments", "comments")):
        console.print("[dim]no matches[/dim]")


@app.command()
def card(
    selector: Annotated[str, typer.Argument(help=f"Card: {REF_HELP}.")],
    as_json: JsonOpt = False,
) -> None:
    """Everything known about one card."""
    try:
        detail = query.card_detail(open_readonly(), selector)
    except LookupError as exc:
        fail(str(exc))
        return
    if as_json:
        emit(detail, True)
        return
    nested = {
        k: detail.pop(k)
        for k in (
            "members",
            "checklists",
            "custom_fields",
            "attachments",
            "comments",
            "activity",
        )
    }
    emit(detail, False, title=detail["name"])
    for checklist in nested.pop("checklists"):
        emit(checklist["items"], False, title=f"Checklist: {checklist['name']}")
    for name, records in nested.items():
        if records:
            emit(records, False, title=name.replace("_", " ").title())


@app.command()
def sql(statement: str, as_json: JsonOpt = False) -> None:
    """Run a read-only SQL query against the local store."""
    try:
        emit(query.rows(open_readonly(), statement), as_json)
    except sqlite3.Error as exc:
        fail(str(exc))


@app.command()
def export(
    out: Annotated[
        Path, typer.Option(help="Output JSON file ('-' for stdout).")
    ] = Path("-"),
) -> None:
    """Export current state as nested boards → lists → cards JSON."""
    text = json.dumps(query.export_state(open_readonly()), indent=2, default=str)
    if str(out) == "-":
        print(text)
    else:
        out.write_text(text)
        err.print(f"wrote {out}")


@app.command("report")
def report_cmd(
    workspace: Annotated[
        str | None, typer.Option(help="Workspace id (default: all open boards).")
    ] = None,
    board: BoardOpt = None,
    cards: Annotated[
        str | None,
        typer.Option(
            "--cards",
            help="List the cards behind one metric "
            "(e.g. stale:year, due:overdue, activity:2026-09:moved).",
        ),
    ] = None,
    grain: Annotated[
        str, typer.Option(help="Activity periods: month or year.")
    ] = "month",
    as_json: JsonOpt = False,
) -> None:
    """What is there, what is alive, what is stuck (same figures as /report)."""
    from . import report as reports

    conn = open_readonly()
    try:
        sc = reports.scope(conn, workspace, board)
        if cards:
            emit(
                reports.cards(conn, sc.board_ids, cards),
                as_json,
                title=f"{reports.describe(cards)} · {sc.label}",
                columns=(
                    "ref",
                    "name",
                    "board",
                    "list",
                    "date_last_activity",
                    "due",
                    "open_items",
                ),
            )
            return
        data = reports.build(conn, sc, grain)
    except (reports.ReportError, refs.RefError) as exc:
        fail(str(exc))
        return
    if as_json:
        emit(data, True)
        return
    t = data["totals"]
    console.print(
        f"[bold]{data['scope']}[/bold]: {t['boards']} boards, {t['lists']} lists, {t['open']} open cards "
        f"({t['stale']} with no activity for {data['stale_days']}+ days), {t['archived']} archived, "
        f"{t['local']} changed locally"
    )
    emit(
        [
            {"metric": s["key"], "last active": s["label"], "cards": s["count"]}
            for s in data["stale"]
        ],
        False,
        title="Open cards by last activity",
    )
    emit(
        [
            {"metric": d["key"], "due": d["label"], "cards": d["count"]}
            for d in data["due"]
        ],
        False,
        title="Due dates",
    )
    emit(
        [
            {
                k: b[k]
                for k in (
                    "name",
                    "open",
                    "stale",
                    "active_30d",
                    "created_30d",
                    "archived",
                    "last_activity",
                )
            }
            for b in data["boards"]
        ],
        False,
        title="Boards",
    )
    periods = data["activity"]["periods"][-12:]
    emit(
        [
            {
                "period": p["period"],
                "created": p["created"],
                "cards active": p["cards_active"],
                **p["kinds"],
            }
            for p in periods
        ],
        False,
        title=f"Activity (last {len(periods)} {grain}s)",
    )


# --- web -----------------------------------------------------------------------------


@app.command()
def serve(
    host: str = "127.0.0.1",
    port: int = 8421,
    reload: Annotated[
        bool, typer.Option(help="Auto-reload on code changes (development).")
    ] = False,
    read_only: Annotated[
        bool,
        typer.Option(
            "--read-only", help="Audit mode: the server refuses every change."
        ),
    ] = False,
    background: Annotated[
        bool,
        typer.Option(
            "--background",
            help="Run as a managed background process "
            "(see `procs list`; stop with `procs stop web:PORT`).",
        ),
    ] = False,
) -> None:
    """Run the local web UI (boards, card panel, local edits, audit).

    The server is recorded in the process registry as web:PORT. Processes it
    starts itself (embedding servers) are owned by it and stopped when it exits."""
    import os
    import signal
    import sys

    import uvicorn

    from . import procs
    from .web import create_app

    name = f"web:{port}"
    health = f"http://{host}:{port}/healthz"
    config = state.config()
    if background:
        args = [sys.executable, "-m", "treeeeeeeeeeeello"]
        if state.config_path:
            args += ["--config", str(state.config_path)]
        args += [
            "--data-dir",
            str(config.data_dir.resolve()),
            "serve",
            "--host",
            host,
            "--port",
            str(port),
        ]
        args += ["--reload"] if reload else []
        args += ["--read-only"] if read_only else []
        try:
            proc = procs.spawn(
                name,
                "web",
                args,
                log_path=config.data_dir / "logs" / f"web-{port}.log",
                port=port,
                health_url=health,
                match="treeeeeeeeeeeello",
                data_dir=config.data_dir,
                wait_s=60,
            )
        except procs.ProcError as exc:
            fail(str(exc))
            return
        console.print(
            f"{name}: pid {proc.pid} at http://{host}:{port} (log {proc.log})"
        )
        return
    try:
        web_app = create_app(config, state.env_file, read_only=read_only)
    except (FileNotFoundError, ConfigError, SchemaOutdated) as exc:
        fail(str(exc))
        return
    existing = procs.get(name)
    if existing is not None and existing.pid != os.getpid():
        fail(
            f"{name} is already running (pid {existing.pid}, owner {existing.owner}); "
            f"stop it with `treeeeeeeeeeeello procs stop {name}`"
        )
        return
    if existing is None:
        procs.register_self(
            name,
            "web",
            port=port,
            health_url=health,
            data_dir=config.data_dir,
            log_path=config.data_dir / "logs" / "server.log",
        )
    os.environ[procs.OWNER_ENV] = (
        name  # what this server starts, it owns (and stops on exit)
    )

    def exit_on_sigterm(signum: int, frame: object) -> None:
        raise SystemExit(128 + signum)

    # uvicorn shuts down gracefully on SIGTERM, then re-raises it to the handler that
    # was installed before it; the default one would kill us before `finally` runs.
    signal.signal(signal.SIGTERM, exit_on_sigterm)
    err.print(
        f"treeeeeeeeeeeello UI on http://{host}:{port}"
        + (" (read-only)" if read_only else "")
    )
    try:
        if reload:
            # Reload needs an import string; hand the resolved paths to devserver via the environment.
            if state.config_path:
                os.environ["TREEEEEEEEEEEELLO_CONFIG"] = str(state.config_path)
            if state.data_dir:
                os.environ["TREEEEEEEEEEEELLO_DATA_DIR"] = str(state.data_dir)
            os.environ["TREEEEEEEEEEEELLO_READ_ONLY"] = "1" if read_only else ""
            uvicorn.run(
                "treeeeeeeeeeeello.web.devserver:app",
                host=host,
                port=port,
                reload=True,
                reload_dirs=[str(Path(__file__).parent)],
            )
        else:
            uvicorn.run(web_app, host=host, port=port)
    finally:
        stopped = procs.stop_many(procs.all_procs(owner=name))
        if stopped:
            err.print(f"stopped what this server started: {', '.join(stopped)}")
        procs.forget(name)


# --- interchange (TIX): boards from any source ---------------------------------------

tix_app = typer.Typer(
    no_args_is_help=True,
    help="TIX interchange: bring boards from other systems in (and out). "
    "See docs/INTERCHANGE.md.",
)
app.add_typer(tix_app, name="interchange")


def _print_problems(problems: list) -> None:
    for p in problems:
        colour = "red" if p.level == "error" else "yellow"
        console.print(f"[{colour}]{p.level}[/{colour}] {p.pointer or '/'}: {p.message}")


@tix_app.command("validate")
def tix_validate(
    path: Annotated[Path, typer.Argument(help="A TIX document (*.tix.json).")],
    as_json: JsonOpt = False,
) -> None:
    """Check a document against the schema and its references (exit 1 on errors)."""
    from . import interchange

    try:
        problems = interchange.check(interchange.load(path), path.parent)
    except interchange.InvalidDocument as exc:
        problems = exc.problems
    if as_json:
        emit(
            [
                {"level": p.level, "pointer": p.pointer, "message": p.message}
                for p in problems
            ],
            True,
        )
    elif problems:
        _print_problems(problems)
    else:
        console.print(f"{path}: valid {interchange.FORMAT}")
    if any(p.level == "error" for p in problems):
        raise typer.Exit(1)


@tix_app.command("import")
def tix_import(
    path: Annotated[
        Path, typer.Argument(help="A TIX document, or the input of --from.")
    ],
    from_: Annotated[
        str | None,
        typer.Option(
            "--from",
            help="Convert with this adapter first (see `interchange adapters`).",
        ),
    ] = None,
    option: Annotated[
        list[str] | None,
        typer.Option("--option", "-o", help="Adapter option key=value (repeatable)."),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Show what would be added, changed and removed; write nothing.",
        ),
    ] = False,
    as_json: JsonOpt = False,
) -> None:
    """Import boards into the store: validated, idempotent, one run per import."""
    from . import interchange
    from .interchange import importer

    config = state.config()
    try:
        doc, base_dir = _document(path, from_, option)
        with Store(config.db_path) as store:
            if dry_run:
                result = importer.import_document(
                    store, doc, config.data_dir, base_dir, dry_run=True
                )
            else:
                with store.sync_lock():
                    result = importer.import_document(
                        store, doc, config.data_dir, base_dir
                    )
    except interchange.InvalidDocument as exc:
        _print_problems(exc.problems)
        raise typer.Exit(1) from None
    except (
        SyncBusy,
        OSError,
        ValueError,
    ) as exc:  # includes AdapterError (a ValueError): named, not a traceback
        fail(str(exc))
        return
    if as_json:
        emit(result, True)
        return
    d = result["diff"]
    console.print(
        f"source [bold]{result['source']['key']}[/bold] ({result['source']['system']}): "
        f"{result['boards']} board(s)"
        + (" · dry run, nothing written" if dry_run else f" · run #{result['run']}")
    )
    for bucket in ("added", "changed", "removed"):
        if d[bucket]:
            console.print(
                f"  {bucket}: "
                + ", ".join(f"{n} {k}" for k, n in sorted(d[bucket].items()))
            )
    console.print(f"  unchanged: {sum(d['unchanged'].values())} object(s)")
    for w in result["warnings"]:
        console.print(f"  [yellow]{w}[/yellow]")
    if not dry_run:
        console.print(
            f"  wrote {result['versions_added']} version(s), {result['tombstones']} removal(s), "
            f"{result['files_copied']} file(s)"
        )


@tix_app.command("export")
def tix_export(
    board: Annotated[
        list[str] | None,
        typer.Option("--board", help=f"Board to export (repeatable): {REF_HELP}."),
    ] = None,
    workspace: Annotated[
        str | None, typer.Option(help="Every open board of this workspace id.")
    ] = None,
    out: Annotated[
        Path, typer.Option("-o", "--out", help="Output file ('-' for stdout).")
    ] = Path("-"),
    key: Annotated[
        str,
        typer.Option(
            help="source.key for the document (namespaces ids when imported)."
        ),
    ] = "export",
    mirror_only: Annotated[
        bool, typer.Option("--mirror-only", help="Leave out local edits.")
    ] = False,
    files: Annotated[
        bool,
        typer.Option(
            "--files/--no-files",
            help="Copy stored attachment files next to the document.",
        ),
    ] = True,
) -> None:
    """Export boards (from any source) as a TIX document."""
    from .interchange import exporter

    conn = open_readonly()
    ids: list[str] = []
    for ref in board or []:
        ids += query.board_scope(conn, ref) or []
    if workspace:
        ids += [
            r[0]
            for r in conn.execute(
                "SELECT id FROM boards WHERE workspace_id = ? AND closed = 0 AND deleted = 0",
                (workspace,),
            )
        ]
    if not ids:
        fail("choose boards: --board (repeatable) or --workspace")
        return
    files_dir = out.parent if files and str(out) != "-" else None
    doc = exporter.export(
        conn,
        list(dict.fromkeys(ids)),
        key=key,
        local_edits=not mirror_only,
        files_dir=files_dir,
    )
    text = json.dumps(doc, indent=1, ensure_ascii=False)
    if str(out) == "-":
        print(text)
    else:
        out.write_text(text + "\n")
        cards = sum(len(b["cards"]) for b in doc["boards"])
        err.print(f"wrote {out}: {len(doc['boards'])} board(s), {cards} card(s)")


@tix_app.command("adapters")
def tix_adapters(as_json: JsonOpt = False) -> None:
    """Translators available to --from (built in, and from [interchange] adapters directories)."""
    from .interchange import adapters

    found = adapters.all_adapters(state.config())
    emit(
        [
            {
                "name": a.name,
                "system": a.system,
                "input": a.input_help,
                "description": a.description,
                "options": ", ".join(f"{k}: {v}" for k, v in a.options.items()),
                "from": "built in"
                if a.__module__.startswith("treeeeeeeeeeeello.")
                else a.__module__,
            }
            for a in found.values()
        ],
        as_json,
        title="TIX adapters",
        columns=("name", "input", "description", "options"),
    )


@tix_app.command("convert")
def tix_convert(
    path: Annotated[
        Path, typer.Argument(help="The adapter's input: a file or a folder.")
    ],
    from_: Annotated[
        str, typer.Option("--from", help="Adapter (see `interchange adapters`).")
    ],
    option: Annotated[
        list[str] | None,
        typer.Option("--option", "-o", help="Adapter option key=value (repeatable)."),
    ] = None,
    out: Annotated[
        Path, typer.Option("--out", help="Output file ('-' for stdout).")
    ] = Path("-"),
) -> None:
    """Translate a source into a TIX document (validated before it is written)."""
    from . import interchange
    from .interchange.adapters import AdapterError

    try:
        doc, base_dir = _document(path, from_, option)
        problems = interchange.check(doc, base_dir)
    except (AdapterError, OSError, ValueError) as exc:
        fail(f"{from_}: {exc}")
        return
    _print_problems(problems)
    if any(p.level == "error" for p in problems):
        fail(
            "the adapter produced an invalid document (a bug in the adapter): nothing written"
        )
        return
    text = json.dumps(doc, indent=1, ensure_ascii=False)
    if str(out) == "-":
        print(text)
    else:
        out.write_text(text + "\n")
        cards = sum(len(b.get("cards", [])) for b in doc["boards"])
        err.print(
            f"wrote {out}: {len(doc['boards'])} board(s), {cards} card(s) from {from_}"
        )
    for warning in (doc.get("source", {}).get("x") or {}).get("warnings", []):
        err.print(f"[yellow]warning[/yellow] {warning}")


@tix_app.command("check")
def tix_check(
    adapter_name: Annotated[
        str, typer.Argument(help="Adapter to check (see `interchange adapters`).")
    ],
    path: Annotated[Path, typer.Argument(help="A real input for it.")],
    option: Annotated[
        list[str] | None,
        typer.Option("--option", "-o", help="Adapter option key=value (repeatable)."),
    ] = None,
    pages: Annotated[
        bool,
        typer.Option(
            "--pages/--no-pages",
            help="Also crawl every page of a server on the result.",
        ),
    ] = True,
    as_json: JsonOpt = False,
) -> None:
    """Conformance: convert, validate, deterministic, import, idempotent, rebuild, round trip, pages (exit 1 on failure)."""
    from . import smoke as smoke_mod
    from .interchange import adapters, conformance

    try:
        adapter = adapters.get(adapter_name, state.config())
    except ValueError as exc:
        fail(str(exc))
        return
    parsed = dict(o.split("=", 1) for o in option or [] if "=" in o)

    def crawl(data_dir: Path) -> list[str]:
        with managed_server(None, owner="interchange-check", data_dir=data_dir) as (
            url,
            _pid,
        ):
            summary = smoke_mod.crawl(url, max_pages=150).summary()
        return [f"{f['url']}: {f['problem']}" for f in summary["failures"]]

    result = conformance.run(adapter, path, parsed, pages=crawl if pages else None)
    if as_json:
        emit(
            {
                "ok": result.ok,
                "steps": [s.__dict__ for s in result.steps],
                "warnings": result.warnings,
            },
            True,
        )
    else:
        for s in result.steps:
            console.print(
                f"{'[green]✓[/green]' if s.ok else '[red]✗[/red]'} {s.name:<14} {s.detail}"
            )
        for w in result.warnings:
            console.print(f"[yellow]warning[/yellow] {w}")
        console.print(
            f"\n{adapter_name}: "
            + (
                "[green]conforms[/green]"
                if result.ok
                else "[red]does not conform[/red]"
            )
        )
    if not result.ok:
        raise typer.Exit(1)


ADAPTER_TEMPLATE = '''"""{title}: a TIX adapter (docs/INTERCHANGE.md).

Input: {input_help}. This starting point reads a JSON file shaped like
{name}.sample.json; change `convert` to read your source. Keep it deterministic
(ids from the source, never from row numbers or the clock) and side-effect free.

    treeeeeeeeeeeello interchange check {name} {sample}
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from treeeeeeeeeeeello.interchange.adapters import Adapter, AdapterError, iso_time, palette_color, slugify


class {cls}(Adapter):
    name = "{name}"
    system = "{name}"
    description = "{title} (edit me)"
    input_help = "{input_help}"
    options = {{"key": "source key (default: {name})"}}

    def convert(self, path: Path, options: dict[str, str]) -> dict[str, Any]:
        self.check_options(options, self.options)
        data = json.loads(path.read_text())
        items = data.get("items")
        if not isinstance(items, list):
            raise AdapterError("expected an object with an 'items' list")
        statuses = list(dict.fromkeys(item.get("status") or "Open" for item in items))
        return {{
            "format": "tix/1",
            "source": self.source(options.get("key") or "{name}", "{name}", data.get("name") or "{title}"),
            "complete": True,
            "boards": [{{
                "id": data.get("id") or "main",
                "name": data.get("name") or "{title}",
                "lists": [{{"id": slugify(s), "name": s}} for s in statuses],
                "cards": [{{
                    "id": str(item["id"]),
                    "ref": str(item["id"]),
                    "name": item["title"],
                    "list": slugify(item.get("status") or "Open"),
                    **({{"description": item["notes"]}} if item.get("notes") else {{}}),
                    **({{"due": iso_time(item["due"])}} if iso_time(item.get("due")) else {{}}),
                }} for item in items],
            }}],
        }}
'''

ADAPTER_SAMPLE = {
    "id": "example",
    "name": "Example source",
    "items": [
        {
            "id": 1,
            "title": "Write the adapter",
            "status": "Doing",
            "notes": "Start from the scaffold.",
        },
        {
            "id": 2,
            "title": "Run the conformance check",
            "status": "To do",
            "due": "2026-12-01",
        },
        {"id": 3, "title": "Import for real", "status": "To do"},
    ],
}


@tix_app.command("new-adapter")
def tix_new_adapter(
    name: Annotated[str, typer.Argument(help="Adapter name, e.g. linear, jira-cloud.")],
    directory: Annotated[
        Path,
        typer.Option(
            "--dir", help="Where your adapters live (add it to [interchange] adapters)."
        ),
    ] = Path("adapters"),
    input_help: Annotated[
        str, typer.Option("--input", help="What the adapter reads, for --help texts.")
    ] = "a JSON export",
) -> None:
    """Scaffold a working adapter plus a sample input it converts (then: interchange check)."""
    import re as _re

    if not _re.fullmatch(r"[a-z][a-z0-9-]*", name):
        fail("names are lowercase letters, digits and dashes, starting with a letter")
        return
    module = directory / f"{name.replace('-', '_')}.py"
    sample = directory / f"{name}.sample.json"
    if module.exists() or sample.exists():
        fail(f"{module} or {sample} already exists: not overwriting")
        return
    directory.mkdir(parents=True, exist_ok=True)
    title = name.replace("-", " ").title()
    cls = "".join(part.title() for part in name.split("-")) + "Adapter"
    module.write_text(
        ADAPTER_TEMPLATE.format(
            name=name, title=title, cls=cls, input_help=input_help, sample=sample
        )
    )
    sample.write_text(json.dumps(ADAPTER_SAMPLE, indent=2) + "\n")
    registered = directory.resolve() in state.config().adapter_dirs
    console.print(f"wrote {module} and {sample}")
    if not registered:
        console.print(
            f'next: add it to your config so --from {name} finds it:\n\n  [interchange]\n  adapters = ["{directory}"]\n'
        )
    console.print(f"then: treeeeeeeeeeeello interchange check {name} {sample}")


def _document(
    path: Path, adapter_name: str | None, options: list[str] | None
) -> tuple[dict, Path]:
    """(TIX document, folder its relative file paths resolve against)."""
    from . import interchange

    if adapter_name is None:
        return interchange.load(path), path.parent
    from .interchange import adapters

    adapter = adapters.get(adapter_name, state.config())
    parsed = dict(o.split("=", 1) for o in options or [] if "=" in o)
    return adapter.convert(path, parsed), (path if path.is_dir() else path.parent)


# --- managed processes ------------------------------------------------------------

procs_app = typer.Typer(
    no_args_is_help=True,
    help="Managed processes (web and embedding servers): list, stop, logs.",
)
app.add_typer(procs_app, name="procs")

DEFAULT_WEB_PORT = 8421


def known_ports() -> list[int]:
    """Ports this project's servers use by default: the web UI and every embedding profile."""
    from .embedding.profiles import from_config

    try:
        _, profiles = from_config(state.config())
    except ConfigError:
        profiles = {}
    return [DEFAULT_WEB_PORT, *(p.port for p in profiles.values())]


def human_uptime(seconds: int) -> str:
    from .timespan import breakdown

    return breakdown(seconds)


@procs_app.command("list")
def procs_list(as_json: JsonOpt = False) -> None:
    """Every process this project started (any data dir), and unregistered ones of ours."""
    from . import procs

    rows, strays = procs.summary(known_ports())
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
    from . import procs

    live = procs.all_procs()
    live_names = {p.name for p in live}
    chosen = [
        p
        for p in live
        if all_
        or p.name in (names or ())
        or (owner and p.owner == owner)
        or (owner_gone and procs.owner_gone(p, live_names))
    ]
    unknown = sorted(set(names or ()) - live_names)
    if not (chosen or orphans or unknown):
        fail(
            "nothing chosen: name processes, or use --all / --owner / --owner-gone / --orphans"
        )
    for name in unknown:
        console.print(f"{name}: not running")
    for name in procs.stop_many(chosen):
        console.print(f"{name}: stopped")
    if orphans:
        for port, pid, cmd in procs.orphans(known_ports(), procs.looks_ours):
            procs.kill_pid(pid)
            console.print(f"orphan pid {pid} on port {port}: stopped ({cmd[:80]})")


@procs_app.command("logs")
def procs_logs(
    name: str,
    lines: Annotated[int, typer.Option("-n", help="Lines from the end.")] = 40,
) -> None:
    """The last lines of a managed process's log."""
    from . import procs

    proc = procs.get(name)
    if proc is None:
        fail(f"{name}: not running (see `procs list`)")
        return
    if not proc.log:
        fail(f"{name}: has no log file")
        return
    console.print(f"[dim]{proc.log}[/dim]")
    print(proc.log_tail(lines))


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

    from . import procs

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


@app.command()
def smoke(
    url: Annotated[
        str | None,
        typer.Option(
            help="A running server (default: start a managed one for this run)."
        ),
    ] = None,
    max_pages: Annotated[int, typer.Option(help="Stop after this many pages.")] = 250,
    per_pattern: Annotated[
        int, typer.Option(help="Examples of each kind of page (ids normalised).")
    ] = 3,
    models: Annotated[
        bool,
        typer.Option(
            "--models", help="Also open model-backed endpoints (queues embedding jobs)."
        ),
    ] = False,
    as_json: JsonOpt = False,
) -> None:
    """Open every kind of page and report anything broken (exit 1 on failures)."""
    from . import smoke as smoke_mod

    with managed_server(url, owner="smoke") as (base, _pid):
        result = smoke_mod.crawl(
            base, max_pages=max_pages, per_pattern=per_pattern, models=models
        )
    summary = result.summary()
    if as_json:
        emit(summary, True)
    else:
        console.print(
            f"{summary['pages']} pages ({summary['patterns']} kinds) checked; "
            f"{len(summary['failures'])} failed; skipped {summary['skipped'] or 'none'}"
        )
        if summary["failures"]:
            emit(
                summary["failures"],
                False,
                title="Failures",
                columns=("url", "problem", "found_on", "excerpt"),
            )
        emit(
            summary["slowest"],
            False,
            title="Slowest pages",
            columns=("url", "status", "ms"),
        )
    if summary["failures"]:
        raise typer.Exit(1)


@app.command()
def loadtest(
    users: Annotated[
        int, typer.Option(help="Simulated people on the board at once.")
    ] = 50,
    seconds: Annotated[
        float, typer.Option(help="How long everyone stays (after the ramp-up).")
    ] = 30,
    board: BoardOpt = None,
    url: Annotated[
        str | None,
        typer.Option(
            help="A running server (default: start a managed one for this run)."
        ),
    ] = None,
    cursor_hz: Annotated[
        float, typer.Option(help="Cursor updates per second while a person is active.")
    ] = 10,
    active: Annotated[
        float, typer.Option(help="Share of people moving their cursor at any time.")
    ] = 0.5,
    view_every: Annotated[
        float, typer.Option(help="Seconds between opening card panels, per person.")
    ] = 20,
    write_every: Annotated[
        float,
        typer.Option(
            help="Seconds between card moves per person (0: no writes). "
            "Writes change the store: use a copy (--data-dir)."
        ),
    ] = 0,
    max_p95_ms: Annotated[
        float | None,
        typer.Option(
            help="Fail (exit 1) if any request kind or op delivery has a "
            "p95 above this, or if anything errored."
        ),
    ] = None,
    as_json: JsonOpt = False,
) -> None:
    """Simulate many people on one board (live socket + HTTP) and report latency, message rates and server load."""
    from . import loadtest as lt

    if write_every and state.data_dir is None and url is None:
        fail(
            "writes change the store: point --data-dir at a copy (e.g. data/repro), or pass --url"
        )
        return
    conn = open_readonly()
    board_ids = (
        query.board_scope(conn, board)
        if board
        else [
            conn.execute(
                "SELECT board_id FROM cards WHERE closed = 0 AND deleted = 0 GROUP BY board_id"
                " ORDER BY count(*) DESC LIMIT 1"
            ).fetchone()[0]
        ]
    )
    board_id = board_ids[0]
    cards = [
        r[0]
        for r in conn.execute(
            "SELECT id FROM eff_cards WHERE board_id = ? AND is_open = 1", (board_id,)
        )
    ]
    lists = [
        r[0]
        for r in conn.execute(
            "SELECT id FROM lists WHERE board_id = ? AND closed = 0", (board_id,)
        )
    ]
    with managed_server(url, owner="loadtest") as (url, pid):
        err.print(
            f"load test: {users} people on board {board_id} ({len(cards)} cards) at {url} for {seconds:.0f}s"
            + (
                f", a move every ~{write_every:.0f}s each"
                if write_every
                else ", read-only"
            )
        )
        result = lt.run(
            lt.Plan(
                url=url,
                board=board_id,
                cards=cards,
                lists=lists,
                users=users,
                seconds=seconds,
                cursor_hz=cursor_hz,
                active=active,
                view_every=view_every,
                write_every=write_every,
                server_pid=pid,
            )
        )
    breaches = []
    if max_p95_ms is not None:
        for kind, p in [
            *result["http_ms"].items(),
            ("op delivery", result["op_delivery_ms"]),
        ]:
            if p["p95"] is not None and p["p95"] > max_p95_ms:
                breaches.append(f"{kind}: p95 {p['p95']} ms > {max_p95_ms} ms")
    if result["errors"]:
        breaches.append(f"errors: {result['errors']}")
    result["breaches"] = breaches
    if as_json:
        emit(result, True)
    else:
        rows = [{"measure": f"HTTP {k}", **v} for k, v in result["http_ms"].items()]
        rows += [
            {"measure": "socket connect", **result["ws_connect_ms"]},
            {"measure": "op delivery (POST → others)", **result["op_delivery_ms"]},
        ]
        emit(rows, False, title=f"Latency (ms) · {users} people · {seconds:.0f}s")
        emit(
            {
                "messages / person / s": result["received_per_person_s"],
                "KB / person / s": result["kb_per_person_s"],
                "received by type": result["received"],
                "server CPU %": result["server_cpu_pct"],
                "server RSS MB": result["server_rss_mb"],
                "errors": result["errors"] or "none",
            },
            False,
            title="Load",
        )
        for breach in breaches:
            err.print(f"[red]over threshold[/red] {breach}")
    if breaches:
        raise typer.Exit(1)


# --- local edit layer ------------------------------------------------------------


def local_layer() -> tuple[Store, LocalLayer]:
    store = Store(state.config().db_path)
    return store, LocalLayer(store.conn, actor="cli")


@local_app.command("pending")
def local_pending(board: BoardOpt = None, as_json: JsonOpt = False) -> None:
    """Fields where local state differs from the Trello mirror."""
    store, layer = local_layer()
    with store:
        board_ids = query.board_scope(store.conn, board)
        result = [
            p
            for p in layer.pending()
            if board_ids is None or p["board_id"] in board_ids
        ]
    emit(
        result,
        as_json,
        title="Pending local changes",
        columns=("kind", "id", "label", "field", "trello", "local", "trello_moved"),
    )


@local_app.command("ops")
def local_ops(limit: int = 50, as_json: JsonOpt = False) -> None:
    """The append-only local edit log, newest first."""
    store, layer = local_layer()
    with store:
        emit(
            layer.ops(limit),
            as_json,
            title="Local ops",
            columns=(
                "id",
                "at",
                "actor",
                "op",
                "kind",
                "target_id",
                "payload",
                "reverted",
            ),
        )


def local_card_id(conn: sqlite3.Connection, ref: str) -> str:
    return ref if ref.startswith("local-") else refs.resolve_one(conn, "card", ref)


@local_app.command("edit")
def local_edit(
    card: Annotated[str, typer.Argument(help=f"Card: {REF_HELP}, or a local-… id.")],
    name: str | None = None,
    description: str | None = None,
    list_: Annotated[
        str | None,
        typer.Option(
            "--list", help="Move to this list (ref; scoped to the card's board)."
        ),
    ] = None,
    archive: Annotated[bool | None, typer.Option("--archive/--unarchive")] = None,
) -> None:
    """Edit a card locally."""
    store, layer = local_layer()
    with store:
        try:
            card_id = local_card_id(store.conn, card)
            if list_ is not None:
                list_id = refs.resolve_one(
                    store.conn, "list", list_, [layer.card(card_id)["board_id"]]
                )
                layer.move_card(card_id, list_id, prev_id=None, next_id=None)
            fields = {
                k: v
                for k, v in (("name", name), ("description", description))
                if v is not None
            }
            if archive is not None:
                fields["closed"] = int(archive)
            if fields:
                layer.update("card", card_id, **fields)
        except (LookupError, LocalError) as exc:
            fail(str(exc))
            return
    console.print(f"updated {card_id}")


@local_app.command("add")
def local_add(
    list_: Annotated[str, typer.Argument(metavar="LIST", help=f"List: {REF_HELP}.")],
    name: str,
    board: BoardOpt = None,
) -> None:
    """Create a local-only card at the bottom of a list."""
    store, layer = local_layer()
    with store:
        try:
            list_id = refs.resolve_one(
                store.conn, "list", list_, query.board_scope(store.conn, board)
            )
            console.print(f"created {layer.create_card(list_id, name)}")
        except (LookupError, LocalError) as exc:
            fail(str(exc))


@local_app.command("note")
def local_note(
    card: Annotated[str, typer.Argument(help=f"Card: {REF_HELP}, or a local-… id.")],
    text: str,
) -> None:
    """Attach a local note to a card."""
    store, layer = local_layer()
    with store:
        try:
            console.print(
                f"note op {layer.add_note(local_card_id(store.conn, card), text)}"
            )
        except (LookupError, LocalError) as exc:
            fail(str(exc))


@local_app.command("revert")
def local_revert(op_id: int) -> None:
    """Revert one local op (by appending a revert op)."""
    store, layer = local_layer()
    with store:
        try:
            console.print(f"reverted op {op_id} with op {layer.revert(op_id)}")
        except LocalError as exc:
            fail(str(exc))


@local_app.command("repair")
def local_repair() -> None:
    """Rewrite the local patch table from the op log (when `doctor` says they disagree)."""
    store, layer = local_layer()
    try:
        differed = layer.repair()
    finally:
        store.close()
    console.print(
        f"local patches rewritten from the op log ({differed} row(s) differed)"
    )


@local_app.command("reset")
def local_reset(
    card: Annotated[str, typer.Argument(help=f"Card: {REF_HELP}, or a local-… id.")],
) -> None:
    """Revert every local edit on a card, returning it to Trello's state."""
    store, layer = local_layer()
    with store:
        try:
            card_id = local_card_id(store.conn, card)
            console.print(f"reverted {layer.reset('card', card_id)} ops on {card_id}")
        except (LookupError, LocalError) as exc:
            fail(str(exc))


# --- plugins & synthetic workspaces ------------------------------------------------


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


# --- model calls (transparency) and reference implementation -------------------------


@models_app.command("calls")
def models_calls(
    run: Annotated[
        int | None, typer.Option(help="Only calls made by this plugin run.")
    ] = None,
    card: Annotated[
        str | None,
        typer.Option(help=f"Only calls that included this card: {REF_HELP}."),
    ] = None,
    limit: int = 50,
    as_json: JsonOpt = False,
) -> None:
    """Recorded model calls, newest first. `models call ID` shows one in full."""
    conn = open_readonly()
    card_id = refs.resolve_one(conn, "card", card) if card else None
    emit(
        model_calls(conn, run, card_id, limit),
        as_json,
        title="Model calls",
        columns=(
            "id",
            "at",
            "run_id",
            "purpose",
            "model",
            "status",
            "error",
            "duration_ms",
            "prompt_tokens",
            "completion_tokens",
            "cards",
            "request_bytes",
            "response_bytes",
        ),
    )


@models_app.command("call")
def models_call(call_id: int, as_json: JsonOpt = False) -> None:
    """One model call exactly as sent and received: URL, headers, request body, response body."""
    try:
        detail = model_call_detail(open_readonly(), call_id)
    except LookupError as exc:
        fail(str(exc))
        return
    if as_json:
        emit(detail, True)
        return
    for key in ("request_body", "response_body"):
        try:
            detail[key] = json.dumps(
                json.loads(detail[key] or "null"), indent=2, ensure_ascii=False
            )
        except json.JSONDecodeError:
            pass
    meta = {
        k: v
        for k, v in detail.items()
        if k not in ("request_body", "response_body", "cards")
    }
    emit(meta, False, title=f"Model call #{call_id}")
    if detail["cards"]:
        emit(detail["cards"], False, title="Cards included")
    console.rule("request body (exactly as sent)")
    print(detail["request_body"])
    console.rule("response body (exactly as received)")
    print(detail["response_body"])


@models_app.command("reference")
def models_reference(
    model: Annotated[
        str,
        typer.Argument(
            help="Hugging Face repo of the reference model, e.g. Qwen/Qwen3-Embedding-0.6B."
        ),
    ],
    trust_remote_code: Annotated[
        bool, typer.Option(help="Required by some models' own code (e.g. nomic).")
    ] = False,
    as_json: JsonOpt = False,
) -> None:
    """The model's own published config via its reference implementation (isolated, pinned env)."""
    from .embedding import reference

    try:
        result = reference.encode(model, [], trust_remote_code=trust_remote_code)
    except reference.ReferenceError as exc:
        fail(str(exc))
        return
    info = {k: v for k, v in vars(result).items() if k != "vectors"}
    emit(info, as_json, title=f"Reference config: {model}")


@models_app.command("profile-text")
def models_profile_text(
    board: Annotated[
        list[str] | None, typer.Option(help=f"Board scope: {REF_HELP} (repeatable).")
    ] = None,
    status_: Annotated[
        str, typer.Option("--status", help="open | archived | all")
    ] = "open",
    as_json: JsonOpt = False,
) -> None:
    """Length profile of what would be embedded: titles, descriptions, comments, attachments."""
    from .plugins.units import iter_units, profile

    conn = open_readonly()
    card_ids = [c["id"] for c in plugin_cards.load(conn, boards=board, status=status_)]
    units = list(iter_units(conn, card_ids, state.config().data_dir))
    emit(
        profile(units),
        as_json,
        title=f"Text units in {len(card_ids)} cards (characters / whitespace words)",
    )


@models_app.command("replay")
def models_replay(
    call_id: Annotated[
        int, typer.Argument(help="A recorded embedding call (`models calls`).")
    ],
    split: Annotated[
        bool,
        typer.Option(
            help="Also send each input on its own, to see if the batch matters."
        ),
    ] = False,
    batch: Annotated[
        bool,
        typer.Option(
            help="Send the whole batch (--no-batch with --split: inputs one by one only, in order)."
        ),
    ] = True,
    only: Annotated[
        str | None,
        typer.Option(help="Only these input indices, in this order (e.g. 11,0,10)."),
    ] = None,
    compare: Annotated[
        bool,
        typer.Option(
            help="Cosine of each replayed vector to the originally recorded one."
        ),
    ] = False,
    as_json: JsonOpt = False,
) -> None:
    """Resend a recorded embedding request exactly as it was sent; report which inputs
    come back invalid (null/NaN). Replays are recorded like any other call."""
    from .embedding import server
    from .models import ModelClient, cosine, invalid_vectors

    with Store(state.config().db_path) as store:
        row = store.conn.execute(
            "SELECT model, request_body, response_body FROM model_calls WHERE id = ?",
            (call_id,),
        ).fetchone()
        if row is None:
            fail(f"no model call #{call_id}")
            return
        inputs = json.loads(row["request_body"])["input"]
        order = [int(i) for i in only.split(",")] if only else list(range(len(inputs)))
        inputs = [inputs[i] for i in order]
        profile = next(
            (p for p in embedding_profiles(None) if p.name == row["model"]), None
        )
        if profile is None:
            fail(
                f"call #{call_id} used {row['model']!r}, which is not a configured embedding profile"
            )
            return
        if not server.healthy(profile):
            server.start(profile.data_dir, profile)
        client = ModelClient(profile.model_config(), store.conn)

        tokens = [server.tokenize_count(profile, t) for t in inputs]
        rows = [
            {
                "input": order[i],
                "tokens": tokens[i],
                "chars": len(t),
                "text": t[:60].replace("\n", " "),
            }
            for i, t in enumerate(inputs)
        ]
        title = f"Replay of #{call_id}: {len(inputs)} inputs, {sum(tokens)} tokens, context {profile.context}"
        if batch:  # exactly as sent; validation bypassed to see what came back
            new_id, data = client.request(
                "POST",
                "/embeddings",
                {"model": profile.name, "input": inputs},
                f"replay of #{call_id} (batch of {len(inputs)})",
                [],
            )
            replayed = [
                r["embedding"] for r in sorted(data["data"], key=lambda r: r["index"])
            ]
            bad = set(invalid_vectors(replayed))
            if compare:
                recorded = {
                    r["index"]: r["embedding"]
                    for r in json.loads(row["response_body"])["data"]
                }
                for i, vec in enumerate(replayed):
                    old = recorded.get(order[i])
                    rows[i]["cosine_to_recorded"] = (
                        None
                        if i in bad or old is None or invalid_vectors([old])
                        else round(cosine(vec, old), 6)
                    )
            for i, row in enumerate(rows):
                row["batch"] = "INVALID" if i in bad else "ok"
            title += f"; batch replayed as call #{new_id}: {len(bad)} invalid"
        if split or not batch:
            for i, text in enumerate(inputs):
                one_id, one = client.request(
                    "POST",
                    "/embeddings",
                    {"model": profile.name, "input": [text]},
                    f"replay of #{call_id} input {i} alone",
                    [],
                )
                rows[i]["alone"] = (
                    "INVALID"
                    if invalid_vectors([one["data"][0]["embedding"]])
                    else "ok"
                )
                rows[i]["call"] = one_id
    emit(rows, as_json, title=title)


@models_app.command("verify")
def models_verify(as_json: JsonOpt = False) -> None:
    """Audit every stored embedding against the verbatim response recorded in model_calls."""
    from .plugins.vectors import verify

    with Store(state.config().db_path) as store:
        report = verify(store.conn)
    emit(report, as_json, title="Embedding index audit")
    if report["mismatched"]:
        raise typer.Exit(1)


# --- local embedding models (llama.cpp) --------------------------------------------


def embedding_profiles(names: list[str] | None) -> list:
    from .embedding.profiles import from_config

    _default, profiles = from_config(state.config())
    if not profiles:
        fail("no [embedding.profiles.*] configured in workspaces.config.toml")
    chosen = names or list(profiles)
    unknown = [n for n in chosen if n not in profiles]
    if unknown:
        fail(f"unknown profile(s) {unknown}; configured: {', '.join(profiles)}")
    return [profiles[n] for n in chosen]


ProfilesArg = Annotated[
    list[str] | None, typer.Argument(help="Profile names (default: all configured).")
]


@embed_app.command("serve")
def embed_serve(
    profiles: ProfilesArg = None,
    server_arg: Annotated[
        list[str] | None,
        typer.Option(
            help="Extra llama-server flag for this start (repeatable; for experiments; permanent ones go in the profile's server_args)."
        ),
    ] = None,
) -> None:
    """Start llama-server for each profile (idempotent; waits until healthy)."""
    from .embedding import server

    for profile in embedding_profiles(profiles):
        try:
            pid = server.start(
                state.config().data_dir, profile, extra=tuple(server_arg or ())
            )
        except server.ServerError as exc:
            fail(str(exc))
            return
        console.print(f"{profile.name}: pid {pid} at {profile.base_url}")


@embed_app.command("stop")
def embed_stop(profiles: ProfilesArg = None) -> None:
    """Stop llama-server processes started by `embed serve`."""
    from .embedding import server

    for profile in embedding_profiles(profiles):
        console.print(
            f"{profile.name}: {'stopped' if server.stop(state.config().data_dir, profile) else 'not running'}"
        )


@embed_app.command("status")
def embed_status(as_json: JsonOpt = False) -> None:
    """Configured embedding profiles and whether their servers are up."""
    from .embedding import server

    data_dir = state.config().data_dir
    emit(
        [
            {
                "profile": p.name,
                "reference": p.reference,
                "port": p.port,
                "context": p.context,
                "pooling": p.pooling or "(model default)",
                "prompts": ", ".join(sorted(p.prompts)) or "none",
                "pid": server.running_pid(data_dir, p),
                "healthy": server.healthy(p),
                "model_file": p.gguf.name if p.gguf.exists() else f"MISSING {p.gguf}",
            }
            for p in embedding_profiles(None)
        ],
        as_json,
        title="Embedding profiles",
    )


@embed_app.command("cards")
def embed_cards(
    profile_name: Annotated[
        str | None,
        typer.Option("--profile", help="Profile (default: [embedding] default)."),
    ] = None,
    template: Annotated[
        str,
        typer.Option(
            help="Card text T0–T5, or sub-documents U-mean / U-head / U-mean/md / U-mean/md512c (see `embed templates`)."
        ),
    ] = "T3",
    purpose: Annotated[str, typer.Option(help="document | clustering")] = "document",
    board: Annotated[
        list[str] | None, typer.Option(help=f"Board scope: {REF_HELP} (repeatable).")
    ] = None,
    status_: Annotated[
        str, typer.Option("--status", help="open | archived | all")
    ] = "open",
) -> None:
    """Pre-compute card embeddings (only new or changed text is sent; every call recorded)."""
    from .plugins.vectors import Embedder

    profile = (
        embedding_profiles([profile_name])[0]
        if profile_name
        else default_profile(state.config())
    )
    if profile is None:
        fail("no default embedding profile; pass --profile")
        return
    with Store(state.config().db_path) as store:
        cards = plugin_cards.load(store.conn, boards=board, status=status_)
        before = (
            store.conn.execute("SELECT max(id) FROM model_calls").fetchone()[0] or 0
        )
        try:
            Embedder(
                profile, store.conn, progress=lambda m, *_: err.print(f"  {m}")
            ).embed_cards(cards, template, purpose)
        except (ModelError, ValueError) as exc:
            fail(str(exc))
            return
        calls = store.conn.execute(
            "SELECT count(*) FROM model_calls WHERE id > ?", (before,)
        ).fetchone()[0]
    console.print(
        f"{len(cards)} cards embedded with {profile.name} {template}/{purpose} ({calls} model calls)"
    )


@embed_app.command("templates")
def embed_templates(
    card: Annotated[
        str | None,
        typer.Option(help=f"Show a card's exact text under each template: {REF_HELP}."),
    ] = None,
) -> None:
    """Card text compositions (T0–T5), optionally rendered for one card exactly as embedded."""
    from .plugins.vectors import TEMPLATES, card_context, compose

    if card is None:
        emit(
            [{"template": k, "composition": v} for k, v in TEMPLATES.items()],
            False,
            title="Templates",
        )
        return
    conn = open_readonly()
    card_id = refs.resolve_one(conn, "card", card)
    row = plugin_cards.load_by_ids(conn, [card_id])[0]
    ctx = card_context(conn, [card_id]).get(card_id)
    for key in TEMPLATES:
        console.rule(f"{key}: {TEMPLATES[key]}")
        print(compose(row, key, ctx))
    console.rule("Sub-document templates (see `embed units --card`)")
    from .plugins.subdocs import POOLED

    for key, text in POOLED.items():
        print(f"{key}: {text}")


@embed_app.command("units")
def embed_units(
    card: Annotated[
        str | None,
        typer.Option(help=f"One card's sub-documents with exact text: {REF_HELP}."),
    ] = None,
    profile_name: Annotated[
        str | None, typer.Option("--profile", help="Profile (default: all).")
    ] = None,
    as_json: JsonOpt = False,
) -> None:
    """Sub-documents: per-kind totals, or one card's chunks with spans, tokens and text."""
    conn = open_readonly()
    where, params = ["1 = 1"], []
    if profile_name:
        where.append("profile = ?")
        params.append(profile_name)
    if card is None:
        emit(
            query.rows(
                conn,
                "SELECT profile, chunker, kind, COUNT(*) AS units, COUNT(DISTINCT source_id) AS sources,"
                " COUNT(DISTINCT card_id) AS cards, MAX(of_n) AS max_chunks, MAX(tokens) AS max_tokens,"
                f" CAST(AVG(tokens) AS INTEGER) AS avg_tokens FROM units WHERE {' AND '.join(where)}"
                " GROUP BY profile, chunker, kind ORDER BY profile, chunker, kind",
                params,
            ),
            as_json,
            title="Sub-documents per kind",
        )
        return
    card_id = refs.resolve_one(conn, "card", card)
    rows = query.rows(
        conn,
        "SELECT profile, chunker, unit_key, kind, idx, of_n, char_start, char_end, tokens, text"
        f" FROM units WHERE card_id = ? AND {' AND '.join(where)}"
        " ORDER BY profile, chunker, kind = 'head' DESC, kind, source_id, idx",
        [card_id, *params],
    )
    if as_json:
        emit(rows, True)
        return
    for r in rows:
        console.rule(
            f"{r['profile']} {r['chunker']} · {r['unit_key']} · chunk {r['idx'] + 1}/{r['of_n']}"
            f" · chars {r['char_start']}–{r['char_end']} · {r['tokens']} tokens"
        )
        print(r["text"])


@cluster_app.command("sweep")
def cluster_sweep(
    profiles: ProfilesArg = None,
    template: Annotated[
        str,
        typer.Option(
            help="Card vectors: U-mean/md512c (content only, default), U-mean, U-head, T0–T5."
        ),
    ] = "U-mean/md512c",
    board: Annotated[
        list[str] | None, typer.Option(help=f"Board scope: {REF_HELP} (repeatable).")
    ] = None,
    subsamples: Annotated[
        int, typer.Option(help="80% subsamples per setting for the stability score.")
    ] = 3,
    top: Annotated[
        int, typer.Option(help="Rows to print per profile (all are recorded).")
    ] = 15,
    as_json: JsonOpt = False,
) -> None:
    """Run every clustering setting in the grid on the same card vectors; record and rank them.

    Shape (clusters, noise %, largest %), silhouette (cosine, clustered cards),
    NMI with Trello lists (weak external signal), stability (ARI vs 80%
    subsamples). Printed rows: HDBSCAN settings with noise ≤ 50%, most stable
    first; open /explore to read the clusters of any setting."""
    import time

    from .plugins import sweep

    with Store(state.config().db_path) as store:
        for profile in embedding_profiles(profiles):
            started = time.perf_counter()
            try:
                result = sweep.sweep(
                    store.conn,
                    profile,
                    template,
                    board,
                    subsamples=subsamples,
                    progress=lambda m, *_: err.print(f"  {m}", end="\r"),
                )
            except (ModelError, ValueError, LookupError) as exc:
                fail(str(exc))
                return
            seconds = time.perf_counter() - started
            sweep_id = sweep.record(store.conn, result, board, subsamples, seconds)
            if as_json:
                emit({"id": sweep_id, **result}, True)
                continue
            rows = sorted(
                (
                    r
                    for r in result["rows"]
                    if r["method"] == "hdbscan" and r["noise_pct"] <= 50
                ),
                key=lambda r: -(r["stability"] or 0),
            )[:top]
            rows += [r for r in result["rows"] if r["method"] == "kmeans"]
            emit(
                [
                    {
                        k: r.get(k)
                        for k in (
                            "method",
                            "reducer",
                            "dims",
                            "min_cluster_size",
                            "min_samples",
                            "selection",
                            "k",
                            "clusters",
                            "noise_pct",
                            "largest_pct",
                            "median_size",
                            "silhouette",
                            "list_nmi",
                            "stability",
                        )
                    }
                    for r in rows
                ],
                False,
                title=f"Sweep #{sweep_id}: {profile.name} {template}, {result['cards']} cards,"
                f" {len(result['rows'])} settings, {seconds:.0f}s",
            )


@cluster_app.command("sweeps")
def cluster_sweeps(
    template: Annotated[
        str | None, typer.Option(help="Only sweeps of this card text.")
    ] = None,
    max_noise: Annotated[
        float,
        typer.Option(help="Keep settings leaving at most this % of cards unclustered."),
    ] = 35,
    max_largest: Annotated[
        float,
        typer.Option(help="…and whose largest cluster holds at most this % of cards."),
    ] = 15,
    top: Annotated[
        int, typer.Option(help="Settings per sweep, most stable first.")
    ] = 5,
    as_json: JsonOpt = False,
) -> None:
    """Newest recorded sweep per profile × card text: the most stable settings within the limits."""
    from .plugins import sweep

    out = []
    for s in sweep.latest(open_readonly(), template):
        rows = sorted(
            (
                r
                for r in s["rows"]
                if r["noise_pct"] <= max_noise and r["largest_pct"] <= max_largest
            ),
            key=lambda r: -(r["stability"] or 0),
        )[:top]
        for r in rows:
            out.append(
                {
                    "sweep": s["id"],
                    "profile": s["profile"],
                    "template": s["template"],
                    "method": r["method"],
                    "reducer": r.get("reducer", "pca")
                    if r["method"] == "hdbscan"
                    else None,
                    **{
                        k: r.get(k)
                        for k in (
                            "dims",
                            "min_cluster_size",
                            "min_samples",
                            "selection",
                            "k",
                            "clusters",
                            "noise_pct",
                            "largest_pct",
                            "silhouette",
                            "list_nmi",
                            "stability",
                        )
                    },
                }
            )
    emit(
        out,
        as_json,
        title=f"Most stable settings with noise ≤ {max_noise}% and largest cluster ≤ {max_largest}%",
    )


@embed_app.command("audit")
def embed_audit(
    profiles: ProfilesArg = None,
    sample: Annotated[
        int, typer.Option(help="Real text units to compare per purpose.")
    ] = 24,
    threshold: Annotated[
        float, typer.Option(help="Minimum cosine between runtime and reference.")
    ] = 0.99,
    as_json: JsonOpt = False,
) -> None:
    """Does each profile work? Prompts match the model's published config, llama.cpp vectors
    match the reference implementation on real card text, and the longest unit fits."""
    from .embedding import reference, server
    from .embedding.audit import audit_profile

    config = state.config()
    conn = open_readonly()
    report = []
    with Store(config.db_path) as store:
        for profile in embedding_profiles(profiles):
            try:
                server.start(config.data_dir, profile)
                report.append(
                    audit_profile(
                        store.conn,
                        conn,
                        config.data_dir,
                        profile,
                        sample,
                        threshold,
                        progress=lambda m, *_: err.print(f"  {m}"),
                    )
                )
            except (server.ServerError, reference.ReferenceError, ModelError) as exc:
                report.append(
                    {
                        "profile": profile.name,
                        "verdict": "FAIL",
                        "error": str(exc)[:500],
                    }
                )
    emit(
        report,
        as_json,
        title="Embedding audit",
        columns=(
            "profile",
            "verdict",
            "prompts",
            "query_min_cosine",
            "document_min_cosine",
            "longest_unit_tokens",
            "context",
            "error",
        ),
    )
    if any(r["verdict"] != "PASS" for r in report):
        raise typer.Exit(1)


# --- retrieval evaluation ------------------------------------------------------------


@eval_app.command("seed")
def eval_seed() -> None:
    """Add the starter queries (themes that recur across the boards)."""
    from .plugins import evaluation

    with Store(state.config().db_path) as store:
        added = evaluation.seed_queries(store.conn)
    console.print(f"{added} queries added")


@eval_app.command("run")
def eval_run(
    profile: Annotated[
        list[str] | None, typer.Option(help="Embedding profiles (default: all).")
    ] = None,
    template: Annotated[
        list[str] | None,
        typer.Option(help="Strategies (default: T0 T2 T3 T5 U-mean U-head U-max)."),
    ] = None,
    depth: int = 10,
) -> None:
    """Rank all cards per query under every strategy (profile × template + BM25) and store the top-k."""
    from .plugins import evaluation

    with Store(state.config().db_path) as store:
        try:
            run_id = evaluation.run(
                store.conn,
                embedding_profiles(profile),
                template or list(evaluation.DEFAULT_TEMPLATES),
                depth,
                progress=lambda m, *_: err.print(f"  {m}"),
            )
        except (ModelError, ValueError) as exc:
            fail(str(exc))
            return
    console.print(
        f"eval run {run_id} stored; judge results at /eval in the web UI, then `eval metrics`"
    )


@eval_app.command("metrics")
def eval_metrics(
    run: Annotated[int | None, typer.Option(help="Eval run (default: latest).")] = None,
    as_json: JsonOpt = False,
) -> None:
    """Per-strategy recall@10, MRR, nDCG@10 from your judgments (unjudged = not relevant)."""
    from .plugins import evaluation

    conn = open_readonly()
    run_id = run or (evaluation.latest_run(conn) or {}).get("id")
    if not run_id:
        fail("no eval run yet; `eval run`")
        return
    emit(evaluation.metrics(conn, run_id), as_json, title=f"Eval run {run_id}")


# --- spec introspection ----------------------------------------------------------

SpecOpt = Annotated[
    Path | None,
    typer.Option("--spec", help="OpenAPI JSON (default: newest in ./priv/)."),
]


@spec_app.command("paths")
def spec_paths(
    contains: Annotated[str | None, typer.Argument()] = None,
    spec_file: SpecOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """GET endpoints, optionally filtered by substring."""
    emit(
        spec.paths(spec.load_spec(spec.find_spec(spec_file)), contains),
        as_json,
        title="Endpoints",
    )


@spec_app.command("params")
def spec_params(path: str, spec_file: SpecOpt = None, as_json: JsonOpt = False) -> None:
    """Query/path parameters of a GET endpoint."""
    try:
        emit(
            spec.parameters(spec.load_spec(spec.find_spec(spec_file)), path),
            as_json,
            title=path,
        )
    except KeyError as exc:
        fail(str(exc))


@spec_app.command("schema")
def spec_schema(
    name: Annotated[str | None, typer.Argument()] = None,
    spec_file: SpecOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """List object schemas, or the fields of one (e.g. Card, Board, Action)."""
    doc = spec.load_spec(spec.find_spec(spec_file))
    if name is None:
        emit([{"schema": n} for n in spec.schema_names(doc)], as_json, title="Schemas")
    else:
        emit(spec.schema_fields(doc, name), as_json, title=name)
