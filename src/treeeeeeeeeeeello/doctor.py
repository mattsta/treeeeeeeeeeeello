"""Health checks for an installation, in groups: setup, store, sync and files,
machine, models. Each check says what it found and, when something is off, what
to do about it. Used by `treeeeeeeeeeeello doctor` and /ops.

Status: ok · info (worth knowing) · warn (act soon) · fail (broken now).

The default checks read little and take well under a second beyond SQLite's
quick_check; `deep` adds the ones that read every byte.
"""

from __future__ import annotations

import hashlib
import platform
import re
import shutil
import sqlite3
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from importlib import resources as package_files
from pathlib import Path
from typing import Any

from . import chat, procs, resources, storage
from .config import AppConfig, ConfigError, load_credentials
from .local import LocalLayer
from .store import SCHEMA_VERSION, body_text, connect, recorded_schema_version
from .timespan import breakdown

WAL_WARN_MB = 256
DISK_WARN_GB = 2.0
SYNC_WARN_DAYS = 7
BACKUP_WARN_DAYS = 14
LOGS_WARN_BYTES = 200_000_000
COMPACT_HINT_BYTES = 50_000_000  # uncompressed model bodies worth compacting
VACUUM_HINT_SHARE = 0.2  # of the store file being free space …
VACUUM_HINT_BYTES = 50_000_000  # … and at least this much
STUCK_AFTER_HOURS = 1  # a run unfinished for longer was interrupted
MIN_SQLITE = (3, 43)  # octet_length()


@dataclass
class Check:
    name: str
    status: str
    detail: str
    fix: str = ""
    group: str = ""


def _age_days(iso: str | None) -> float | None:
    if not iso:
        return None
    when = datetime.fromisoformat(iso)
    return (datetime.now(UTC) - when).total_seconds() / 86400


def _some(items: list[str], shown: int = 3) -> str:
    """The first few of many, for a one-line detail."""
    more = len(items) - shown
    return ", ".join(items[:shown]) + (f" and {more} more" if more > 0 else "")


# --- setup -----------------------------------------------------------------------


def _config_check(config: AppConfig) -> Check:
    return Check(
        "config",
        "ok" if config.workspaces else "warn",
        f"{len(config.workspaces)} workspace(s), {len((config.embedding or {}).get('profiles', {}))} embedding "
        f"profile(s); data dir {config.data_dir}",
        ""
        if config.workspaces
        else "copy workspaces.config.example.toml to workspaces.config.toml and list yours",
    )


def _credentials_check(config: AppConfig, env_file: Path) -> Check:
    try:
        found = load_credentials(env_file)
    except ConfigError as exc:
        needed = bool(config.workspaces)
        return Check(
            "Trello credentials",
            "warn" if needed else "info",
            str(exc),
            "see README, Setup" if needed else "only needed to sync from Trello",
        )
    return Check(
        "Trello credentials",
        "ok",
        f"API key and token are set (token from {found.token_source}); `whoami` tests them",
    )


def _versions_check() -> Check:
    old = sqlite3.sqlite_version_info < MIN_SQLITE
    return Check(
        "versions",
        "fail" if old else "ok",
        f"Python {platform.python_version()}, SQLite {sqlite3.sqlite_version}",
        f"use a Python with SQLite {'.'.join(map(str, MIN_SQLITE))} or newer (`uv python install`)"
        if old
        else "",
    )


# --- store -----------------------------------------------------------------------


def _schema_check(db: Path) -> Check:
    version = recorded_schema_version(db)
    return Check(
        "schema",
        "ok" if version == SCHEMA_VERSION else "fail",
        f"v{version} (this version needs v{SCHEMA_VERSION})",
        ""
        if version == SCHEMA_VERSION
        else "run `treeeeeeeeeeeello status` once to upgrade",
    )


def _integrity_check(conn: sqlite3.Connection, deep: bool) -> Check:
    pragma = "integrity_check" if deep else "quick_check"
    result = [r[0] for r in conn.execute(f"PRAGMA {pragma}")]
    return Check(
        f"integrity ({pragma})",
        "ok" if result == ["ok"] else "fail",
        "; ".join(result[:5]),
        ""
        if result == ["ok"]
        else "restore from a backup (`treeeeeeeeeeeello backup` makes one)",
    )


def _foreign_key_check(conn: sqlite3.Connection) -> Check:
    broken = conn.execute(
        'SELECT "table", parent, count(*) FROM pragma_foreign_key_check GROUP BY 1, 2'
    ).fetchall()
    return Check(
        "references",
        "fail" if broken else "ok",
        "; ".join(f"{n} row(s) in {t} name a missing row in {p}" for t, p, n in broken)
        or "every reference between recorded runs, calls and results resolves",
        "rows were removed from outside: restore from a backup" if broken else "",
    )


# (table, column, the table it must exist in): current state, rebuilt from the ledger.
PARENTS = (
    ("lists", "board_id", "boards"),
    ("cards", "board_id", "boards"),
    ("cards", "list_id", "lists"),
    ("checklists", "card_id", "cards"),
    ("check_items", "checklist_id", "checklists"),
    ("attachments", "card_id", "cards"),
    ("card_labels", "card_id", "cards"),
)


def _orphans_check(conn: sqlite3.Connection) -> Check:
    found = []
    for table, column, parent in PARENTS:
        n = conn.execute(
            f"SELECT count(*) FROM {table} t WHERE t.{column} IS NOT NULL"
            f" AND NOT EXISTS (SELECT 1 FROM {parent} p WHERE p.id = t.{column})"
        ).fetchone()[0]
        if n:
            found.append(f"{n} {table} without their {parent.rstrip('s')}")
    return Check(
        "orphaned rows",
        "warn" if found else "ok",
        "; ".join(found) or "every card, list and checklist has its parent",
        "`treeeeeeeeeeeello rebuild` regenerates them from the history; if they stay, "
        "`treeeeeeeeeeeello fetch-all --full`"
        if found
        else "",
    )


def _wal_check(db: Path) -> Check:
    wal = Path(f"{db}-wal")
    wal_mb = wal.stat().st_size / 1e6 if wal.exists() else 0.0
    return Check(
        "write-ahead log",
        "warn" if wal_mb > WAL_WARN_MB else "ok",
        f"{wal_mb:.1f} MB",
        "`treeeeeeeeeeeello ops run checkpoint`, or Checkpoint WAL on /ops (stop long readers first)"
        if wal_mb > WAL_WARN_MB
        else "",
    )


def expected_triggers() -> dict[str, set[str]]:
    """{table: its append-only triggers}, read from the schema files themselves."""
    found: dict[str, set[str]] = {}
    root = package_files.files(__package__)
    for name in ("schema.sql", "plugins/schema.sql", "local_schema.sql"):
        for trigger, table in re.findall(
            r"CREATE TRIGGER IF NOT EXISTS (\w+)\s+BEFORE (?:UPDATE|DELETE) ON (\w+)",
            root.joinpath(name).read_text(),
        ):
            found.setdefault(table, set()).add(trigger)
    return found


def _append_only_checks(conn: sqlite3.Connection) -> list[Check]:
    """The local op log on its own, then every other append-only table."""
    present: dict[str, set[str]] = {"table": set(), "trigger": set()}
    for kind, name in conn.execute(
        "SELECT type, name FROM sqlite_master WHERE type IN ('table', 'trigger')"
    ):
        present[kind].add(name)
    expected = expected_triggers()
    op_log = {"local_ops": expected.pop("local_ops")}
    checks = []
    for name, wanted in (
        ("op log is append-only", op_log),
        ("history is append-only", expected),
    ):
        tables = {t: names for t, names in wanted.items() if t in present["table"]}
        missing = sorted(set().union(*tables.values()) - present["trigger"])
        if missing:
            check = Check(
                name,
                "fail",
                f"missing triggers: {missing}",
                "start the server once without --read-only (it recreates them)",
            )
        elif tables:
            check = Check(
                name, "ok", f"update/delete triggers present ({len(tables)} tables)"
            )
        else:
            check = Check(
                name, "ok", "no op log yet: the first local edit or `serve` creates it"
            )
        checks.append(check)
    return checks


def _local_edits_check(conn: sqlite3.Connection) -> Check:
    try:
        differences = LocalLayer(conn, init_schema=False).verify()
        patches = conn.execute("SELECT count(*) FROM local_patches").fetchone()[0]
    except sqlite3.OperationalError as exc:
        return Check("local edits", "info", f"no local edit layer yet ({exc})")
    return Check(
        "local edits",
        "fail" if differences else "ok",
        f"{len(differences)} patch row(s) disagree with the op log: {differences[:3]}"
        if differences
        else f"{patches} patches match the op log",
        "`treeeeeeeeeeeello local repair` rewrites them from the log"
        if differences
        else "",
    )


def _size_checks(conn: sqlite3.Connection, db: Path) -> list[Check]:
    human = storage.human
    size = db.stat().st_size
    bodies = storage.bodies(conn)
    loose = bodies["uncompressed_bytes"]
    free = storage.pages(conn)["free_bytes"]
    pending = free > max(VACUUM_HINT_BYTES, size * VACUUM_HINT_SHARE)
    return [
        Check(
            "store size",
            "info" if loose > COMPACT_HINT_BYTES else "ok",
            f"{human(size)}; uncompressed model calls take {human(loose)} "
            f"({100 * loose / (size or 1):.0f}%)",
            "`treeeeeeeeeeeello storage compact` compresses them, losing nothing"
            if loose > COMPACT_HINT_BYTES
            else "",
        ),
        Check(
            "free space in the store",
            "info" if pending else "ok",
            f"{human(free)} of {human(size)} is unused",
            "it is reused; `treeeeeeeeeeeello storage vacuum` gives it back to the disk"
            if pending
            else "",
        ),
    ]


def _backup_check(config: AppConfig) -> Check:
    folder = config.data_dir / "backups"
    copies = [
        p for pattern in ("*.sqlite3", "*/*.sqlite3") for p in folder.glob(pattern)
    ]
    if not copies:
        return Check(
            "newest backup",
            "warn",
            f"none in {folder}",
            "`treeeeeeeeeeeello ops run backup`, or Back up now on /ops",
        )
    age = datetime.now(UTC).timestamp() - max(p.stat().st_mtime for p in copies)
    old = age > BACKUP_WARN_DAYS * 86400
    return Check(
        "newest backup",
        "warn" if old else "ok",
        f"{breakdown(age)} ago ({len(copies)} kept)",
        "`treeeeeeeeeeeello ops run backup`, or Back up now on /ops" if old else "",
    )


def _bodies_check(conn: sqlite3.Connection) -> Check:
    broken = []
    for call_id, *stored in conn.execute(
        "SELECT id, request_body, response_body FROM model_calls"
    ):
        try:
            for body in stored:
                body_text(body)
        except (ValueError, storage.zlib.error) as exc:
            broken.append(f"#{call_id} ({exc})")
    return Check(
        "recorded model calls",
        "fail" if broken else "ok",
        f"{len(broken)} unreadable: {_some(broken)}"
        if broken
        else "every body decodes",
        "restore from a backup" if broken else "",
    )


# --- sync and files --------------------------------------------------------------


def _sync_checks(conn: sqlite3.Connection) -> list[Check]:
    last = conn.execute(
        "SELECT max(finished_at) FROM sync_runs WHERE status = 'ok'"
    ).fetchone()[0]
    age = _age_days(last)
    failed = conn.execute(
        "SELECT count(*) FROM sync_runs WHERE status = 'failed' AND started_at >"
        " coalesce((SELECT max(started_at) FROM sync_runs WHERE status = 'ok'), '')"
    ).fetchone()[0]
    due = age is None or age > SYNC_WARN_DAYS or failed
    checks = [
        Check(
            "last sync",
            "warn" if due else "ok",
            (f"{breakdown(age * 86400)} ago" if age is not None else "never")
            + (f"; {failed} failed since" if failed else ""),
            "press Sync now (or `treeeeeeeeeeeello fetch-all`)" if due else "",
        )
    ]
    for workspace, at, error in conn.execute(
        "SELECT workspace, started_at, error FROM sync_runs WHERE status = 'failed' AND id IN"
        " (SELECT max(id) FROM sync_runs GROUP BY workspace) ORDER BY workspace"
    ):
        checks.append(
            Check(
                f"sync of {workspace}",
                "warn",
                f"its last run failed at {at}: {(error or 'no reason recorded')[:200]}",
                f"`treeeeeeeeeeeello fetch-all --workspace {workspace}`, or import that source again",
            )
        )
    return checks


def _attachment_checks(
    conn: sqlite3.Connection, config: AppConfig, deep: bool
) -> list[Check]:
    absent = conn.execute(
        "SELECT count(*) FROM attachments a WHERE a.is_upload = 1"
        " AND NOT EXISTS (SELECT 1 FROM attachment_files f WHERE f.attachment_id = a.id)"
    ).fetchone()[0]
    recorded: dict[Path, tuple[int, str]] = {
        config.data_dir / r["local_path"]: (r["bytes"], r["sha256"])
        for r in conn.execute("SELECT local_path, bytes, sha256 FROM attachment_files")
    }
    lost, wrong = [], []
    for path, (size, sha256) in recorded.items():
        if not path.is_file():
            lost.append(path.name)
        elif path.stat().st_size != size or (
            deep and hashlib.sha256(path.read_bytes()).hexdigest() != sha256
        ):
            wrong.append(path.name)
    stray = [
        str(p.relative_to(config.data_dir))
        for p in storage.files_under(config.attachments_dir)
        if p not in recorded and p.name != ".DS_Store"
    ]
    problems = [
        f"{len(names)} {what}: {_some(names)}"
        for names, what in (
            (lost, "recorded but not on disk"),
            (wrong, "changed since the download"),
        )
        if names
    ]
    return [
        Check(
            "attachment files",
            "warn" if absent else "ok",
            f"{absent} uploaded attachment(s) not stored locally"
            if absent
            else "all stored",
            "`treeeeeeeeeeeello fetch-all` downloads them" if absent else "",
        ),
        Check(
            "attachment contents",
            "fail" if problems else "ok",
            "; ".join(problems)
            or f"{len(recorded)} file(s) match their recorded {'checksum' if deep else 'size'}",
            f"copy them back from a backup ({config.data_dir / 'backups'}/…/attachments)"
            if problems
            else "",
        ),
        Check(
            "unknown attachment files",
            "info" if stray else "ok",
            f"{len(stray)} on disk that no attachment names: {_some(stray)}"
            if stray
            else "none",
            "left by an interrupted download or put there by hand; safe to delete once "
            "no sync is running"
            if stray
            else "",
        ),
    ]


# --- machine ---------------------------------------------------------------------


def _disk_check(config: AppConfig) -> Check:
    free_gb = shutil.disk_usage(config.data_dir).free / 1e9
    return Check(
        "disk",
        "warn" if free_gb < DISK_WARN_GB else "ok",
        f"{free_gb:.1f} GB free under {config.data_dir}",
        "free space: the store, backups and WAL grow here (`storage size` lists what takes it)"
        if free_gb < DISK_WARN_GB
        else "",
    )


def _logs_check(config: AppConfig) -> Check:
    logs = {
        p.name: p.stat().st_size for p in storage.files_under(config.data_dir / "logs")
    }
    total = sum(logs.values())
    biggest = max(logs, key=lambda name: logs[name], default=None)
    return Check(
        "log files",
        "warn" if total > LOGS_WARN_BYTES else "ok",
        f"{len(logs)} file(s), {storage.human(total)}"
        + (f"; biggest {biggest}, {storage.human(logs[biggest])}" if biggest else ""),
        f"delete old ones in {config.data_dir / 'logs'} while what writes them is stopped"
        if total > LOGS_WARN_BYTES
        else "",
    )


def _process_check(ports: list[int]) -> Check:
    rows, strays = procs.summary(ports)
    unhealthy = [r["name"] for r in rows if r["healthy"] is False]
    orphaned = [r["name"] for r in rows if r["owner_gone"]]
    return Check(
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


# --- models ----------------------------------------------------------------------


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
    if missing := storage.missing_shards(server.gguf):
        return Check(
            name,
            "warn",
            f"model file missing or empty: {_some(missing)} (in {server.gguf.parent})",
            "download it, or correct [models.server] gguf",
        )
    return Check(
        name,
        "info",
        f"not running; would start here on first use, budgeting "
        f"{resources.model_need(server.gguf) / resources.GB:.1f} GB",
    )


def _embedding_checks(config: AppConfig) -> list[Check]:
    from .embedding import server
    from .embedding.profiles import from_config

    try:
        _, profiles = from_config(config)
    except Exception as exc:  # noqa: BLE001 - reported as a check
        return [
            Check(
                "embedding profiles",
                "fail",
                f"{type(exc).__name__}: {exc}",
                "fix [embedding] in the config",
            )
        ]
    checks = []
    for p in profiles.values():
        if missing := storage.missing_shards(p.gguf):
            checks.append(
                Check(
                    f"model {p.name}",
                    "warn",
                    f"model file missing or empty: {_some(missing)} (in {p.gguf.parent})",
                    "download it (see README, Local embeddings)",
                )
            )
            continue
        running = server.healthy(p)
        checks.append(
            Check(
                f"model {p.name}",
                "ok" if running else "info",
                "server running" if running else "not running (starts on first use)",
            )
        )
    return checks


def _interrupted_check(conn: sqlite3.Connection) -> Check:
    before = (datetime.now(UTC) - timedelta(hours=STUCK_AFTER_HOURS)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    found = [
        f"{what} #{run_id}"
        for what, sql in (
            ("plugin run", "SELECT id FROM plugin_runs WHERE status = 'running'"),
            ("eval run", "SELECT id FROM eval_runs WHERE finished_at IS NULL"),
        )
        for (run_id,) in conn.execute(
            f"{sql} AND started_at < ? ORDER BY id", (before,)
        )
    ]
    return Check(
        "interrupted runs",
        "info" if found else "ok",
        f"{len(found)} never finished: {_some(found)}" if found else "none",
        "harmless: their results are not used. Run the plugin, board build or eval again"
        if found
        else "",
    )


# --- all of them -----------------------------------------------------------------


def run(
    config: AppConfig,
    deep: bool = False,
    ports: list[int] | None = None,
    env_file: Path = Path(".env"),
) -> list[Check]:
    """Every check, in group order. One that cannot run is itself reported."""
    checks: list[Check] = []

    def add(group: str, name: str, check: Callable[[], Check | list[Check]]) -> None:
        try:
            found = check()
        except (sqlite3.Error, OSError) as exc:
            found = Check(name, "fail", f"could not be checked: {exc}")
        for c in found if isinstance(found, list) else [found]:
            c.group = group
            checks.append(c)

    add("setup", "config", lambda: _config_check(config))
    add("setup", "Trello credentials", lambda: _credentials_check(config, env_file))
    add("setup", "versions", _versions_check)
    db = config.db_path
    if not db.exists():
        checks.append(
            Check(
                "store",
                "fail",
                f"no store at {db}",
                "run `treeeeeeeeeeeello fetch-all`",
                "store",
            )
        )
        return checks
    conn = connect(db, check_same_thread=False, read_only=True)
    try:
        add("store", "schema", lambda: _schema_check(db))
        add("store", "integrity", lambda: _integrity_check(conn, deep))
        add("store", "references", lambda: _foreign_key_check(conn))
        add("store", "orphaned rows", lambda: _orphans_check(conn))
        add("store", "history is append-only", lambda: _append_only_checks(conn))
        add("store", "local edits", lambda: _local_edits_check(conn))
        if deep:
            add("store", "recorded model calls", lambda: _bodies_check(conn))
        add("store", "store size", lambda: _size_checks(conn, db))
        add("store", "write-ahead log", lambda: _wal_check(db))
        add("store", "newest backup", lambda: _backup_check(config))
        add("sync and files", "last sync", lambda: _sync_checks(conn))
        add(
            "sync and files",
            "attachment files",
            lambda: _attachment_checks(conn, config, deep),
        )
        add("machine", "disk", lambda: _disk_check(config))
        add("machine", "log files", lambda: _logs_check(config))
        add("machine", "processes", lambda: _process_check(ports or []))
        add("machine", "memory", _memory_check)
        add("models", "chat model", lambda: _chat_check(config, env_file))
        add("models", "embedding profiles", lambda: _embedding_checks(config))
        add("models", "interrupted runs", lambda: _interrupted_check(conn))
    finally:
        conn.close()
    return checks


def worst(checks: list[Check]) -> str:
    order = {"ok": 0, "info": 1, "warn": 2, "fail": 3}
    return max((c.status for c in checks), key=lambda s: order[s], default="ok")


def as_dicts(checks: list[Check]) -> list[dict[str, Any]]:
    return [asdict(c) for c in checks]
