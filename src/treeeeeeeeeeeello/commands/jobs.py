"""Background jobs of a running web server: list, show, cancel, watch.

Jobs live in the memory of the server that runs them, so these commands ask it
over HTTP. The server is the one the process registry has for this data dir, or
the one at --url.
"""

from __future__ import annotations

import json
import time
from typing import Annotated, Any

import httpx
import typer

from .. import procs
from .common import JsonOpt, console, emit, fail, state

jobs_app = typer.Typer(
    no_args_is_help=True,
    help="Background jobs of the running web server: list, show, cancel, watch.",
)

UrlOpt = Annotated[
    str | None,
    typer.Option(help="The web server to ask (default: the one on this data dir)."),
]

Record = dict[str, Any]


def server_url(url: str | None) -> str:
    if url is not None:
        return url.rstrip("/")
    data_dir = state.config().data_dir.resolve()
    urls = [
        p.health_url.removesuffix("/healthz")
        for p in procs.all_procs(kind="web")
        if p.health_url and p.data_dir == str(data_dir)
    ]
    if not urls:
        fail(
            f"no web server is running on {data_dir}, and jobs live in a running "
            "server: start one with `treeeeeeeeeeeello serve`, or pass --url"
        )
    if len(urls) > 1:
        fail(
            "several web servers are running on this data dir, each with its own "
            f"jobs; pass --url with one of: {', '.join(urls)}"
        )
    return urls[0]


def ask(base: str, path: str, method: str = "GET", **params: str) -> Any:
    try:
        response = httpx.request(method, base + path, params=params, timeout=30)
        body = response.json()
    except httpx.HTTPError as exc:
        fail(f"no answer from {base}: {exc or type(exc).__name__}")
    except httpx.InvalidURL as exc:
        fail(f"not a usable --url: {exc}")
    except ValueError:
        fail(f"{base} does not answer like a treeeeeeeeeeeello web server")
    if response.is_error:
        detail = body.get("detail") if isinstance(body, dict) else None
        fail(str(detail or f"{base}{path}: HTTP {response.status_code}"))
    return body


def percent(job: Record) -> str:
    return "" if job["percent"] is None else f"{job['percent']}%"


@jobs_app.command("list")
def jobs_list(url: UrlOpt = None, as_json: JsonOpt = False) -> None:
    """Jobs the server remembers, newest first."""
    jobs = ask(server_url(url), "/jobs/list.json")
    emit(
        jobs if as_json else [{**j, "progress": percent(j)} for j in jobs],
        as_json,
        title="Jobs",
        columns=("id", "status", "title", "progress", "message", "created_at"),
    )


@jobs_app.command("show")
def jobs_show(
    job_id: Annotated[int, typer.Argument(metavar="ID")],
    url: UrlOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """One job: its state, parameters, steps, and error with traceback."""
    job = ask(server_url(url), f"/jobs/{job_id}.json")
    if as_json:
        emit(job, True)
        return
    steps, trace = job.pop("steps"), job.pop("traceback")
    emit(job, False, title=f"Job #{job_id}")
    emit([{"at": at, "step": step} for at, step in steps], False, title="Steps")
    if trace:
        print(trace)


@jobs_app.command("cancel")
def jobs_cancel(
    job_id: Annotated[int, typer.Argument(metavar="ID")],
    url: UrlOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Cancel a job.

    A queued one is dropped; a running one stops at its next step (work already
    saved is kept). Exits 1 if it had already finished."""
    base = server_url(url)
    before = ask(base, f"/jobs/{job_id}.json")
    job = ask(
        base, f"/jobs/{job_id}/cancel", "POST", why="cancelled from the command line"
    )
    too_late = before["status"] not in ("queued", "running")
    if as_json:
        emit(job, True)
    elif too_late:
        console.print(f"job #{job_id} had already finished ({job['status']})")
    elif job["status"] == "cancelled":
        console.print(f"job #{job_id} cancelled")
    else:
        console.print(f"job #{job_id} will stop at its next step")
    if too_late:
        raise typer.Exit(1)


@jobs_app.command("watch")
def jobs_watch(
    job_id: Annotated[
        int | None,
        typer.Argument(metavar="ID", help="One job (default: every unfinished one)."),
    ] = None,
    url: UrlOpt = None,
    interval: Annotated[
        float, typer.Option(min=0.1, help="Seconds between looks.")
    ] = 1.0,
    as_json: Annotated[
        bool, typer.Option("--json", help="One JSON object per line and change.")
    ] = False,
) -> None:
    """Follow jobs until they finish, one line per change.

    Exits 1 if one of them failed or was cancelled."""
    base = server_url(url)
    seen: dict[int, tuple] = {}
    ended_badly = False
    while True:
        if job_id is not None:
            jobs = [ask(base, f"/jobs/{job_id}.json")]
        else:
            jobs = ask(base, "/jobs/list.json")[::-1]
        active = [j for j in jobs if j["status"] in ("queued", "running")]
        for job in jobs:
            # Without an ID, only what was unfinished while we watched is of interest.
            if job_id is None and job not in active and job["id"] not in seen:
                continue
            now = (job["status"], job["message"], job["percent"])
            if seen.get(job["id"]) == now:
                continue
            seen[job["id"]] = now
            ended_badly |= job["status"] in ("failed", "cancelled")
            if as_json:
                print(json.dumps(job, ensure_ascii=False), flush=True)
            else:
                parts = [f"#{job['id']}", job["status"], percent(job), job["title"]]
                line = " ".join(p for p in parts if p)
                print(f"{line}: {job['message']}", flush=True)
        if not active:
            break
        time.sleep(interval)
    if not seen and not as_json:
        console.print("no unfinished jobs")
    if ended_badly:
        raise typer.Exit(1)


def register(app: typer.Typer) -> None:
    app.add_typer(jobs_app, name="jobs")
