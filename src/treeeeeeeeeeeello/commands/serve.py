"""The web server and what exercises it: serve, smoke, loadtest."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from .. import query
from ..config import ConfigError
from ..store import SchemaOutdated
from .common import (
    BoardOpt,
    JsonOpt,
    console,
    emit,
    err,
    fail,
    managed_server,
    open_readonly,
    state,
)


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

    from .. import procs
    from ..web import create_app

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
                reload_dirs=[str(Path(__file__).parent.parent)],
            )
        else:
            uvicorn.run(web_app, host=host, port=port)
    finally:
        stopped = procs.stop_many(procs.all_procs(owner=name))
        if stopped:
            err.print(f"stopped what this server started: {', '.join(stopped)}")
        procs.forget(name)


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
    from .. import smoke as smoke_mod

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
    from .. import loadtest as lt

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


def register(app: typer.Typer) -> None:
    app.command()(serve)
    app.command()(smoke)
    app.command()(loadtest)
