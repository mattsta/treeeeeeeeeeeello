"""Health checks for an installation: store, local edit layer, sync, disk,
processes, memory, models. Each check says what it found and, when something
is off, what to do about it. Used by `treeeeeeeeeeeello doctor` and /ops.

Status: ok · info (worth knowing) · warn (act soon) · fail (broken now).
"""

from __future__ import annotations

import shutil
import sqlite3
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import chat, procs, resources
from .timespan import breakdown
from .config import AppConfig
from .local import LocalLayer
from .store import SCHEMA_VERSION, recorded_schema_version

WAL_WARN_MB = 256
DISK_WARN_GB = 2.0
SYNC_WARN_DAYS = 7


@dataclass
class Check:
    name: str
    status: str
    detail: str
    fix: str = ""


def _age_days(iso: str | None) -> float | None:
    if not iso:
        return None
    when = datetime.fromisoformat(iso)
    return (datetime.now(UTC) - when).total_seconds() / 86400


def _memory_check() -> Check:
    now = resources.memory()
    if now is None:
        return Check(
            "memory", "info", "can't be measured here, so model servers won't start"
        )
    gb = resources.GB
    held = [
        f"pid {s.pid} {s.rss / gb:.1f} GB"
        for s in resources.model_servers()
        if s.rss >= resources.LARGE_SERVER_BYTES
    ]
    tight = now.pressure in ("warning", "critical")
    return Check(
        "memory",
        "warn" if tight else "ok",
        f"{now.available / gb:.1f} of {now.total / gb:.0f} GB available, pressure {now.pressure}"
        + (f"; big model servers: {', '.join(held)}" if held else ""),
        "model servers won't start until it eases" if tight else "",
    )


def _chat_check(config: AppConfig, env_file: Path) -> Check:
    settings = chat.from_config(config, env_file)
    if settings is None:
        return Check(
            "chat model", "info", "none configured ([models]); llm.categorize needs one"
        )
    name = f"chat model {settings.name}"
    server = settings.model.server
    try:
        served = chat.served_models(settings.model, env_file, wait_s=0)
    except chat.ModelError as exc:
        return Check(name, "warn", str(exc), "check [models] in the config")
    if served is not None:
        return Check(
            name,
            "ok" if settings.name in served else "warn",
            f"running at {settings.model.base_url}, serving {', '.join(served)}",
            "" if settings.name in served else "set chat_model to a model it serves",
        )
    if server is None:
        return Check(
            name,
            "warn",
            f"nothing is running at {settings.model.base_url}",
            "start that server, or configure [models.server]",
        )
    missing = [f for f in resources.gguf_files(server.gguf) if not f.exists()]
    if missing:
        return Check(name, "warn", f"model file missing: {missing[0]}")
    return Check(
        name,
        "info",
        f"not running; would start here on first use, budgeting "
        f"{resources.model_need(server.gguf) / resources.GB:.1f} GB",
    )


def run(
    config: AppConfig,
    deep: bool = False,
    ports: list[int] | None = None,
    env_file: Path = Path(".env"),
) -> list[Check]:
    checks: list[Check] = []
    add = checks.append
    add(
        Check(
            "config",
            "ok" if config.workspaces else "warn",
            f"{len(config.workspaces)} workspace(s), {len((config.embedding or {}).get('profiles', {}))} embedding "
            f"profile(s); data dir {config.data_dir}",
            ""
            if config.workspaces
            else "copy workspaces.config.example.toml to workspaces.config.toml and list yours",
        )
    )
    db = config.db_path
    if not db.exists():
        add(
            Check(
                "store",
                "fail",
                f"no store at {db}",
                "run `treeeeeeeeeeeello fetch-all`",
            )
        )
        return checks
    version = recorded_schema_version(db)
    add(
        Check(
            "schema",
            "ok" if version == SCHEMA_VERSION else "fail",
            f"v{version} (this version needs v{SCHEMA_VERSION})",
            ""
            if version == SCHEMA_VERSION
            else "run `treeeeeeeeeeeello status` once to upgrade",
        )
    )
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        pragma = "integrity_check" if deep else "quick_check"
        result = [r[0] for r in conn.execute(f"PRAGMA {pragma}")]
        add(
            Check(
                f"integrity ({pragma})",
                "ok" if result == ["ok"] else "fail",
                "; ".join(result[:5]),
                ""
                if result == ["ok"]
                else "restore from a backup (`treeeeeeeeeeeello backup` makes one)",
            )
        )
        wal = Path(f"{db}-wal")
        wal_mb = wal.stat().st_size / 1e6 if wal.exists() else 0.0
        add(
            Check(
                "write-ahead log",
                "warn" if wal_mb > WAL_WARN_MB else "ok",
                f"{wal_mb:.1f} MB",
                "checkpoint it from /ops (or stop long readers)"
                if wal_mb > WAL_WARN_MB
                else "",
            )
        )
        triggers = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger'"
            )
        }
        missing = {"local_ops_no_update", "local_ops_no_delete"} - triggers
        add(
            Check(
                "op log is append-only",
                "fail" if missing else "ok",
                f"missing triggers: {sorted(missing)}"
                if missing
                else "update/delete triggers present",
                "start the server once without --read-only (it recreates them)"
                if missing
                else "",
            )
        )
        try:
            differences = LocalLayer(conn, init_schema=False).verify()
            add(
                Check(
                    "local edits",
                    "fail" if differences else "ok",
                    f"{len(differences)} patch row(s) disagree with the op log: {differences[:3]}"
                    if differences
                    else f"{conn.execute('SELECT count(*) FROM local_patches').fetchone()[0]} patches match the op log",
                    "`treeeeeeeeeeeello local repair` rewrites them from the log"
                    if differences
                    else "",
                )
            )
        except sqlite3.OperationalError as exc:
            add(Check("local edits", "info", f"no local edit layer yet ({exc})"))
        last = conn.execute(
            "SELECT max(finished_at) FROM sync_runs WHERE status = 'ok'"
        ).fetchone()[0]
        age = _age_days(last)
        failed = conn.execute(
            "SELECT count(*) FROM sync_runs WHERE status = 'failed' AND started_at >"
            " coalesce((SELECT max(started_at) FROM sync_runs WHERE status = 'ok'), '')"
        ).fetchone()[0]
        add(
            Check(
                "last sync",
                "warn" if age is None or age > SYNC_WARN_DAYS or failed else "ok",
                (f"{breakdown(age * 86400)} ago" if age is not None else "never")
                + (f"; {failed} failed since" if failed else ""),
                "press Sync now (or `treeeeeeeeeeeello fetch-all`)"
                if age is None or age > SYNC_WARN_DAYS or failed
                else "",
            )
        )
        missing_files = conn.execute(
            "SELECT count(*) FROM attachments a WHERE a.is_upload = 1"
            " AND NOT EXISTS (SELECT 1 FROM attachment_files f WHERE f.attachment_id = a.id)"
        ).fetchone()[0]
        add(
            Check(
                "attachment files",
                "warn" if missing_files else "ok",
                f"{missing_files} uploaded attachment(s) not stored locally"
                if missing_files
                else "all stored",
                "`treeeeeeeeeeeello fetch-all` downloads them" if missing_files else "",
            )
        )
    finally:
        conn.close()

    free_gb = shutil.disk_usage(config.data_dir).free / 1e9
    add(
        Check(
            "disk",
            "warn" if free_gb < DISK_WARN_GB else "ok",
            f"{free_gb:.1f} GB free under {config.data_dir}",
            "free space: the store, backups and WAL grow here"
            if free_gb < DISK_WARN_GB
            else "",
        )
    )

    rows, strays = procs.summary(ports or [])
    unhealthy = [r["name"] for r in rows if r["healthy"] is False]
    orphaned = [r["name"] for r in rows if r["owner_gone"]]
    add(
        Check(
            "processes",
            "warn" if unhealthy or orphaned or strays else "ok",
            f"{len(rows)} registered"
            + (f"; unhealthy: {unhealthy}" if unhealthy else "")
            + (f"; owner gone: {orphaned}" if orphaned else "")
            + (f"; {len(strays)} unregistered of ours" if strays else ""),
            "`treeeeeeeeeeeello procs stop --owner-gone` / `--orphans`"
            if orphaned or strays
            else ("see `treeeeeeeeeeeello procs logs NAME`" if unhealthy else ""),
        )
    )

    add(_memory_check())
    add(_chat_check(config, env_file))

    from .embedding import server
    from .embedding.profiles import from_config

    try:
        _, profiles = from_config(config)
    except Exception as exc:  # noqa: BLE001 - reported as a check
        add(
            Check(
                "embedding profiles",
                "fail",
                f"{type(exc).__name__}: {exc}",
                "fix [embedding] in the config",
            )
        )
        profiles = {}
    for p in profiles.values():
        if not p.gguf.exists():
            add(
                Check(
                    f"model {p.name}",
                    "warn",
                    f"model file missing: {p.gguf}",
                    "download it (see README, Local embeddings)",
                )
            )
        else:
            add(
                Check(
                    f"model {p.name}",
                    "ok" if server.healthy(p) else "info",
                    "server running"
                    if server.healthy(p)
                    else "not running (starts on first use)",
                )
            )
    return checks


def worst(checks: list[Check]) -> str:
    order = {"ok": 0, "info": 1, "warn": 2, "fail": 3}
    return max((c.status for c in checks), key=lambda s: order[s], default="ok")


def as_dicts(checks: list[Check]) -> list[dict[str, Any]]:
    return [asdict(c) for c in checks]
