"""Health checks for an installation: store, local edit layer, sync, disk,
processes, embedding models. Each check says what it found and, when something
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

from . import procs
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


def run(
    config: AppConfig, deep: bool = False, ports: list[int] | None = None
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
            else "add [workspaces.<name>] to workspaces.config.toml",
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
