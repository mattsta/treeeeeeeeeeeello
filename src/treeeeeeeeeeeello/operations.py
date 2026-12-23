"""Operator actions: health checks, backup, WAL checkpoint, rebuilds, embedding servers.

One registry for every front end. An Operation only does the work and reports
its progress; it knows nothing about web requests, jobs, or terminals. The /ops
page shows a button for each and runs it as a background job (web/routes/ops.py);
`treeeeeeeeeeeello ops run NAME` runs it in the terminal (commands/ops.py).

To add actions, write a function `(ctx) -> list[Operation]` and list it in
PROVIDERS: both front ends pick them up.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from . import chat, doctor, storage
from .config import AppConfig
from .embedding import server as embed_server
from .embedding.profiles import EmbeddingProfile, default_profile
from .embedding.profiles import from_config as embedding_profiles_from
from .plugins import synthetic as plugin_synthetic
from .store import backup_to, connect, utcnow


class Progress(Protocol):
    def __call__(
        self, message: str, done: int | None = None, total: int | None = None
    ) -> None: ...


@dataclass(frozen=True)
class OperationContext:
    """What operations work on."""

    config: AppConfig
    env_file: Path = Path(".env")


@dataclass(frozen=True)
class Operation:
    """One action. `title` says what this run does (it becomes the job's title),
    `description` explains the action, and `confirm` is a question to ask first.
    `params` holds what was settled when the operation was looked up, such as a
    backup's destination: look it up again for each run. `label` is the button's
    text and `group` the heading it is listed under."""

    name: str
    title: str
    description: str
    run: Callable[[OperationContext, Progress], dict[str, Any]]
    confirm: str | None = None
    params: dict[str, Any] = field(default_factory=dict)
    label: str = ""
    group: str = "store"


def _doctor(ctx: OperationContext, progress: Progress) -> dict[str, Any]:
    """{"status": the worst status, "checks": every check}."""
    progress("checking store, local edits, sync, disk, processes, models")
    profiles = embedding_profiles_from(ctx.config)[1]
    checks = doctor.run(
        ctx.config,
        ports=[*(p.port for p in profiles.values())],
        env_file=ctx.env_file,
    )
    return {"status": doctor.worst(checks), "checks": doctor.as_dicts(checks)}


def _checkpoint(ctx: OperationContext, _progress: Progress) -> dict[str, Any]:
    conn = connect(ctx.config.db_path, check_same_thread=False)
    try:
        busy, frames, done = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    finally:
        conn.close()
    return {"busy": busy, "wal_frames": frames, "checkpointed": done}


def _backup(ctx: OperationContext) -> Operation:
    dest = ctx.config.data_dir / "backups" / utcnow().replace(":", "")

    def run(ctx: OperationContext, progress: Progress) -> dict[str, Any]:
        progress(f"copying the store and attachments to {dest}")
        target, files = backup_to(ctx.config.db_path, ctx.config.attachments_dir, dest)
        return {"store": str(target), "attachment_files": files}

    return Operation(
        "backup",
        f"backup to {dest}",
        "Consistent online copy of the store and attachments into data/backups/<time>",
        run,
        params={"dest": str(dest)},
        label="Back up now",
    )


def _rebuild(ctx: OperationContext, progress: Progress) -> dict[str, Any]:
    conn = connect(ctx.config.db_path, check_same_thread=False)
    try:
        names = [d["name"] for d in plugin_synthetic.definitions(conn)]
        for i, name in enumerate(names):
            progress(f"building {name!r}", i, len(names))
            plugin_synthetic.build(
                conn,
                name,
                embedding=default_profile(ctx.config),
                chat=chat.from_config(ctx.config, ctx.env_file),
                profiles=embedding_profiles_from(ctx.config)[1],
                progress=progress,
            )
    finally:
        conn.close()
    return {"boards": len(names)}


def _embed_start(profile: EmbeddingProfile) -> Operation:
    return Operation(
        f"embed-start:{profile.name}",
        f"start embedding server {profile.name}",
        f"Start the embedding model server of profile {profile.name}",
        lambda ctx, _progress: {
            "pid": embed_server.start(ctx.config.data_dir, profile)
        },
        label=f"Start {profile.name}",
        group="embedding servers",
    )


def _embed_stop(profile: EmbeddingProfile) -> Operation:
    return Operation(
        f"embed-stop:{profile.name}",
        f"stop embedding server {profile.name}",
        f"Stop the embedding model server of profile {profile.name}",
        lambda ctx, _progress: {
            "stopped": embed_server.stop(ctx.config.data_dir, profile)
        },
        label=f"Stop {profile.name}",
        group="embedding servers",
    )


def _core(ctx: OperationContext) -> list[Operation]:
    found = [
        Operation(
            "doctor",
            "health checks (doctor)",
            "Check the store, local edits, sync, disk, processes and models",
            _doctor,
            label="Run health checks",
        ),
        Operation(
            "checkpoint",
            "checkpoint the write-ahead log",
            "Fold the write-ahead log into the store file and truncate it",
            _checkpoint,
            label="Checkpoint WAL",
        ),
        _backup(ctx),
        Operation(
            "rebuild",
            "rebuild every synthetic board",
            "Rebuild every synthetic board from its definition",
            _rebuild,
            confirm="Rebuild every synthetic board now?",
            label="Rebuild all synthetic boards",
        ),
    ]
    for profile in embedding_profiles_from(ctx.config)[1].values():
        found += [_embed_start(profile), _embed_stop(profile)]
    return found


PROVIDERS: list[Callable[[OperationContext], list[Operation]]] = [
    _core,
    storage.operations,
]


def operations(ctx: OperationContext) -> dict[str, Operation]:
    """Every operation available with this config, by name, including a start and
    a stop for each embedding profile."""
    return {op.name: op for provider in PROVIDERS for op in provider(ctx)}


def get(ctx: OperationContext, name: str) -> Operation:
    """The operation called `name`; LookupError if there is none."""
    operation = operations(ctx).get(name)
    if operation is None:
        raise LookupError(f"no operation {name!r}")
    return operation
