"""Backups of the local store: make, list, verify, prune, restore.

Each backup is a directory in `<data dir>/backups/` holding a copy of the store, a
copy of the attachment files, and `manifest.json`: when and why it was made, its
schema version, and how many rows and files it has. A backup is built under a
hidden temporary name, checked, and only then renamed, so a directory with an
ordinary name is always complete. Directories without a manifest (made by an older
version, or by hand) are listed and can be restored, but are never pruned.

Nothing here knows about Typer or FastAPI: commands/backups.py and
web/routes/backups.py call it, and schedule.py runs it on a timer.
"""

from __future__ import annotations

import fcntl
import filecmp
import json
import os
import shutil
import sqlite3
import uuid
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import procs
from .config import DB_FILENAME, AppConfig
from .store import SCHEMA_VERSION, SyncBusy, backup_to, utcnow

MANIFEST = "manifest.json"
FORMAT = 1
SCHEDULED, MANUAL, SAFETY = "scheduled", "manual", "before-restore"
KINDS = (SCHEDULED, MANUAL, SAFETY)
UNKNOWN = "unknown"  # no usable manifest
PARTIAL = ".partial-"  # being written or deleted, by the process whose pid follows
SPARE_BYTES = 50_000_000  # left free on top of what a copy needs
SIDE_FILES = ("-wal", "-shm")

Progress = Callable[..., None]


def _quiet(_message: str, _done: int | None = None, _total: int | None = None) -> None:
    pass


class BackupError(RuntimeError):
    """A backup could not be made, found, pruned or restored."""


class DamagedStore(BackupError):
    """The store copied from does not pass its checks."""


@dataclass(frozen=True)
class Backup:
    name: str
    path: Path
    kind: str
    created_at: str
    schema_version: str | None
    store_bytes: int
    attachments: int | None  # files; None: made without them
    attachment_bytes: int
    manifest: dict[str, Any] | None = None

    @property
    def store(self) -> Path:
        return self.path / DB_FILENAME

    @property
    def size(self) -> int:
        return self.store_bytes + self.attachment_bytes

    @property
    def damaged(self) -> str | None:
        """Why the store was already damaged when it was copied, if it was."""
        return (self.manifest or {}).get("damaged")

    def view(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "created_at": self.created_at,
            "bytes": self.size,
            "schema_version": self.schema_version,
            "attachments": self.attachments,
            "has_manifest": self.manifest is not None,
            "damaged": self.damaged,
            "path": str(self.path),
        }


def folder(config: AppConfig) -> Path:
    return config.data_dir / "backups"


# --- reading ---------------------------------------------------------------------------


def _files(directory: Path) -> tuple[int, int]:
    """(files, bytes) under a directory."""
    count = size = 0
    for path in directory.rglob("*"):
        try:
            if path.is_file():
                size += path.stat().st_size
                count += 1
        except FileNotFoundError:  # a sync renamed its unfinished download
            continue
    return count, size


def _open(db: Path) -> sqlite3.Connection:
    """A store nobody is writing to, opened without leaving anything beside it
    (a plain read-only connection to a WAL store would create -wal and -shm)."""
    if not db.is_file():
        raise BackupError(f"no store at {db}")
    wal = Path(f"{db}-wal")
    pending = wal.exists() and wal.stat().st_size > 0
    options = "mode=ro" if pending else "mode=ro&immutable=1"
    return sqlite3.connect(f"{db.resolve().as_uri()}?{options}", uri=True)


def _schema_version(conn: sqlite3.Connection) -> str | None:
    try:
        row = conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
    except sqlite3.DatabaseError:
        return None
    return row[0] if row else None


def _tables(conn: sqlite3.Connection) -> dict[str, int]:
    names = [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
            " AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]
    return {n: conn.execute(f'SELECT count(*) FROM "{n}"').fetchone()[0] for n in names}


def _read_manifest(path: Path) -> dict[str, Any] | None:
    """The manifest, or None when it is missing or not one we can rely on."""
    try:
        m = json.loads((path / MANIFEST).read_text())
        files = m["attachments"]
        usable = (
            m["format"] == FORMAT
            and m["kind"] in KINDS
            and isinstance(m["name"], str)
            and datetime.fromisoformat(m["created_at"]).tzinfo is not None
            and (m["tables"] is None or isinstance(m["tables"], dict))
            and (files is None or int(files["files"]) + int(files["bytes"]) >= 0)
        )
    except OSError, ValueError, KeyError, TypeError:
        return None
    return m if usable else None


def _load(path: Path) -> Backup | None:
    """The backup in a directory, or None if there is none in it."""
    manifest = _read_manifest(path)
    store = path / DB_FILENAME
    if not store.is_file():
        if manifest is None:
            return None
        store_bytes = 0
    else:
        store_bytes = store.stat().st_size
    if manifest is not None:
        files = manifest["attachments"]
        return Backup(
            manifest["name"] if path.name.startswith(PARTIAL) else path.name,
            path,
            manifest["kind"],
            manifest["created_at"],
            manifest.get("schema_version"),
            store_bytes,
            files["files"] if files else None,
            files["bytes"] if files else 0,
            manifest,
        )
    try:
        with closing(_open(store)) as conn:
            version = _schema_version(conn)
    except sqlite3.DatabaseError:
        version = None
    attachments = path / "attachments"
    count, size = _files(attachments) if attachments.is_dir() else (None, 0)
    made = datetime.fromtimestamp(store.stat().st_mtime, UTC)
    return Backup(
        path.name,
        path,
        UNKNOWN,
        made.strftime("%Y-%m-%dT%H:%M:%SZ"),
        version,
        store_bytes,
        count,
        size,
    )


def list_backups(config: AppConfig) -> list[Backup]:
    """Every backup in the backups folder, newest first."""
    root = folder(config)
    if not root.is_dir():
        return []
    found = []
    for path in root.iterdir():
        if path.name.startswith(".") or not path.is_dir():
            continue
        try:
            backup = _load(path)
        except FileNotFoundError:  # pruned while we looked
            continue
        if backup is not None:
            found.append(backup)
    return sorted(found, key=lambda b: (b.created_at, b.name), reverse=True)


def find(config: AppConfig, name: str, anywhere: bool = False) -> Backup:
    """The backup called `name`; with `anywhere`, also the one in that directory
    (such as one made with `backup DEST`)."""
    for backup in list_backups(config):
        if backup.name == name:
            return backup
    path = Path(name)
    if anywhere and path.is_dir():
        if path.resolve() == config.data_dir.resolve():
            raise BackupError(f"{path} is the live data dir, not a backup")
        if (backup := _load(path)) is not None:
            return backup
    raise LookupError(f"no backup {name!r} in {folder(config)}")


def verify(backup: Backup, progress: Progress = _quiet) -> dict[str, Any]:
    """Open a backup read-only, run quick_check, and compare its row and file counts
    with its manifest. `ok` is true when there are no `problems`."""
    problems: list[str] = []
    notes: list[str] = []
    tables: dict[str, int] = {}
    version = None
    if backup.damaged:
        problems.append(f"the store was damaged when it was copied: {backup.damaged}")
    progress(f"checking the store of {backup.name}")
    try:
        with closing(_open(backup.store)) as conn:
            check = [r[0] for r in conn.execute("PRAGMA quick_check")]
            if check != ["ok"]:
                problems.append(f"quick_check: {'; '.join(check[:5])}")
            tables = _tables(conn)
            version = _schema_version(conn)
    except (sqlite3.DatabaseError, BackupError) as exc:
        problems.append(f"the store cannot be read: {exc}")
    else:
        if version is None:
            problems.append("not a treeeeeeeeeeeello store: no schema version")
    if backup.manifest is None:
        notes.append("no manifest: there are no recorded counts to compare with")
    else:
        expected = backup.manifest["tables"]
        for name in sorted(set(expected or {}) | set(tables)) if expected else ():
            was, now = expected.get(name), tables.get(name)
            if was != now:
                problems.append(f"table {name}: {now} rows, the manifest says {was}")
        if (files := backup.manifest["attachments"]) is not None:
            progress(f"checking the attachment files of {backup.name}")
            count, size = _files(backup.path / "attachments")
            if (count, size) != (files["files"], files["bytes"]):
                problems.append(
                    f"attachments: {count} files with {size} bytes, the manifest says"
                    f" {files['files']} with {files['bytes']}"
                )
    return {
        "name": backup.name,
        "ok": not problems,
        "problems": problems,
        "notes": notes,
        "schema_version": version,
        "tables": tables,
    }


# --- making ----------------------------------------------------------------------------


def new_name() -> str:
    return utcnow().replace(":", "")


def _need_space(where: Path, needed: int, what: str) -> None:
    free = shutil.disk_usage(where).free
    if free < needed + SPARE_BYTES:
        raise BackupError(
            f"not enough free disk for {what}: needs {(needed + SPARE_BYTES) / 1e6:.0f} MB,"
            f" {free / 1e6:.0f} MB free under {where}"
        )


def _store_size(db: Path) -> int:
    paths = (db, Path(f"{db}-wal"))
    return sum(p.stat().st_size for p in paths if p.exists())


def _flush(path: Path) -> None:
    """Have the disk really hold a file or directory before something relies on it."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _settle(db: Path) -> None:
    """Make a copied store one self-contained file (no write-ahead log)."""
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA journal_mode = DELETE")
    _flush(db)


def _hidden(root: Path) -> Path:
    return root / f"{PARTIAL}{os.getpid()}-{uuid.uuid4().hex[:8]}"


def _clear_leftovers(root: Path) -> None:
    """Remove what a process that died while writing or deleting left behind."""
    for path in root.glob(f"{PARTIAL}*"):
        pid = path.name.removeprefix(PARTIAL).split("-")[0]
        if pid.isdigit() and int(pid) != os.getpid() and not procs.alive(int(pid)):
            shutil.rmtree(path, ignore_errors=True)


def _publish(partial: Path, root: Path, name: str, manifest: dict[str, Any]) -> Backup:
    """Write the manifest and give a finished backup its name, or the next free one."""
    for attempt in range(1, 1000):
        chosen = name if attempt == 1 else f"{name}-{attempt}"
        if (root / chosen).exists():
            continue
        path = partial / MANIFEST
        path.write_text(json.dumps({**manifest, "name": chosen}, indent=2) + "\n")
        _flush(path)
        try:
            partial.rename(root / chosen)
        except OSError:
            if (root / chosen).exists():  # someone else took the name just now
                continue
            raise
        _flush(root)
        backup = _load(root / chosen)
        assert backup is not None
        return backup
    raise BackupError(f"no free name like {name} in {root}")


def _make(
    config: AppConfig,
    kind: str,
    name: str | None,
    attachments: bool,
    copy: Callable[[Path], dict[str, Any]],
) -> Backup:
    """Build a backup with `copy(directory)`, which returns what the manifest says
    about the store; nothing is left behind when it fails."""
    if not config.db_path.exists():
        raise BackupError(f"no local store at {config.db_path}")
    root = folder(config)
    root.mkdir(parents=True, exist_ok=True)
    _clear_leftovers(root)
    source = config.attachments_dir
    size = _files(source)[1] if attachments and source.is_dir() else 0
    _need_space(root, _store_size(config.db_path) + size, "a backup")
    partial = _hidden(root)
    created_at = utcnow()
    try:
        about = copy(partial)
        files = None
        if attachments:
            count, size = _files(partial / "attachments")
            files = {"files": count, "bytes": size}
        manifest = {
            "format": FORMAT,
            "kind": kind,
            "created_at": created_at,
            "attachments": files,
            **about,
        }
        return _publish(partial, root, name or new_name(), manifest)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise


def create(
    config: AppConfig,
    kind: str = MANUAL,
    *,
    attachments: bool = True,
    name: str | None = None,
    progress: Progress = _quiet,
    source: sqlite3.Connection | None = None,
) -> Backup:
    """Make and check a backup of the live store. Raises DamagedStore, and keeps
    nothing, if the copy does not pass its checks."""

    def copy(partial: Path) -> dict[str, Any]:
        db, _files_copied = backup_to(
            config.db_path,
            config.attachments_dir if attachments else None,
            partial,
            progress,
            source,
        )
        try:
            _settle(db)
            copied = Backup(partial.name, partial, kind, "", None, 0, None, 0)
            checked = verify(copied, lambda *_: progress("checking the copy"))
        except sqlite3.DatabaseError as exc:
            raise DamagedStore(f"the store cannot be copied: {exc}") from exc
        if not checked["ok"]:
            raise DamagedStore(
                f"the copy does not pass its checks: {'; '.join(checked['problems'])}"
            )
        return {
            "schema_version": checked["schema_version"],
            "tables": checked["tables"],
        }

    return _make(config, kind, name, attachments, copy)


def _keep_damaged(config: AppConfig, why: str, progress: Progress) -> Backup:
    """The files of a store SQLite cannot copy, byte for byte, marked as damaged."""

    def copy(partial: Path) -> dict[str, Any]:
        partial.mkdir()
        progress("copying the damaged store's files as they are")
        for suffix in ("", *SIDE_FILES):
            path = Path(f"{config.db_path}{suffix}")
            if path.exists():
                shutil.copy2(path, partial / path.name)
                _flush(partial / path.name)
        if config.attachments_dir.is_dir():
            shutil.copytree(config.attachments_dir, partial / "attachments")
        return {"schema_version": None, "tables": None, "damaged": why}

    return _make(config, SAFETY, None, True, copy)


# --- pruning ---------------------------------------------------------------------------


def beyond(backups: list[Backup], keep: int) -> list[Backup]:
    """Scheduled backups older than the newest `keep` of them. One that was renamed
    or is a link does not count as scheduled: somebody wanted to keep it."""
    if keep < 1:
        raise BackupError("keep at least one scheduled backup")
    scheduled = [
        b
        for b in backups
        if b.manifest is not None
        and b.kind == SCHEDULED
        and b.manifest["name"] == b.name
        and not b.path.is_symlink()
    ]
    return scheduled[keep:]


def to_prune(
    config: AppConfig, keep: int, progress: Progress = _quiet
) -> tuple[list[Backup], str | None]:
    """(what pruning would delete, the backup spared because every newer scheduled
    one fails verification)."""
    backups = list_backups(config)
    old = beyond(backups, keep)
    if not old:
        return [], None
    kept = [b for b in backups if b.kind == SCHEDULED and b not in old]
    if any(verify(b, progress)["ok"] for b in kept):
        return old, None
    for backup in old:
        if verify(backup, progress)["ok"]:
            return [b for b in old if b != backup], backup.name
    return [], None  # nothing is known to be good: delete nothing


def prune(
    config: AppConfig,
    keep: int,
    only: set[str] | None = None,
    progress: Progress = _quiet,
) -> list[str]:
    """Delete scheduled backups beyond the newest `keep` (of those, only the names
    the user agreed to, when given). Returns the names deleted."""
    removed = []
    for backup in to_prune(config, keep, progress)[0]:
        if only is not None and backup.name not in only:
            continue
        progress(f"deleting {backup.name}")
        # Out of the listing first: a half-deleted backup must not look like one.
        hidden = _hidden(folder(config))
        backup.path.rename(hidden)
        shutil.rmtree(hidden)
        removed.append(backup.name)
    return removed


# --- restoring -------------------------------------------------------------------------


@contextmanager
def sync_lock(data_dir: Path) -> Iterator[None]:
    """The lock a sync or import holds (Store.sync_lock), without opening the store."""
    data_dir.mkdir(parents=True, exist_ok=True)
    with (data_dir / "sync.lock").open("w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SyncBusy(f"a sync or import is running against {data_dir}") from None
        yield  # closing the file releases the lock


def servers(config: AppConfig) -> list[procs.Proc]:
    """Registered web servers for this data dir."""
    here = str(config.data_dir.resolve())
    return [p for p in procs.all_procs(kind="web") if p.data_dir == here]


def _refuse_if_serving(config: AppConfig) -> None:
    if running := servers(config):
        names = ", ".join(p.name for p in running)
        raise BackupError(
            f"a web server is using this store ({names}); stop it first:"
            f" treeeeeeeeeeeello procs stop {running[0].name}"
        )


def _claim(db: Path) -> sqlite3.Connection:
    """The live store, opened so that nobody else can have it open."""
    conn = sqlite3.connect(db, timeout=2, isolation_level=None)
    try:
        # Closing must not touch -wal: for a damaged store it may be the good part.
        conn.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
        conn.execute("PRAGMA locking_mode = EXCLUSIVE")
        conn.execute("BEGIN EXCLUSIVE")
        conn.execute("COMMIT")
    except sqlite3.DatabaseError as exc:
        conn.close()
        code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
        if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise BackupError(
                f"another program has {db} open; close it and try again"
            ) from exc
        raise
    return conn


@dataclass
class _Swap:
    """Renames that can be undone, for putting restored files in place."""

    undo: list[Callable[[], object]]

    def aside(self, path: Path, keep_as: Path) -> None:
        """Move `path` away."""
        keep_as.parent.mkdir(parents=True, exist_ok=True)
        os.replace(path, keep_as)
        self.undo.append(lambda: os.replace(keep_as, path))

    def replace(self, new: Path, path: Path, keep_as: Path) -> None:
        """Put `new` at `path` in one step: there is always a file at `path`."""
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            keep_as.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.link(path, keep_as)
            except OSError:  # a disk without hard links
                shutil.copy2(path, keep_as)
            os.replace(new, path)
            self.undo.append(lambda: os.replace(keep_as, path))
        else:
            os.replace(new, path)
            self.undo.append(lambda: path.unlink(missing_ok=True))

    def roll_back(self) -> None:
        while self.undo:
            self.undo[-1]()
            self.undo.pop()


def _stage_attachments(
    source: Path, live: Path, stage: Path, progress: Progress
) -> tuple[list[Path], int]:
    """Copy the backup's files that are missing or different here into `stage`.
    Returns (their relative paths, how many were already the same)."""
    changed, same = [], 0
    files = sorted(p for p in source.rglob("*") if p.is_file())
    for i, path in enumerate(files):
        if i % 50 == 0:
            progress("comparing attachment files", i, len(files))
        relative = path.relative_to(source)
        if (live / relative).is_file() and filecmp.cmp(
            path, live / relative, shallow=False
        ):
            same += 1
            continue
        target = stage / "new" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        changed.append(relative)
    return changed, same


def restore(
    config: AppConfig, name: str, progress: Progress = _quiet
) -> dict[str, Any]:
    """Replace the live store with a backup, and put back its attachment files
    without removing others. The current store is backed up first. If any step
    fails, the original store and files are left in place or put back.

    Refused while a web server for this data dir runs, a sync or import holds the
    lock, or any other program has the store open."""
    backup = find(config, name, anywhere=True)
    _refuse_if_serving(config)
    checked = verify(backup, progress)
    if not checked["ok"]:
        raise BackupError(
            f"backup {backup.name} is not good, nothing was changed:"
            f" {'; '.join(checked['problems'])}"
        )
    if int(checked["schema_version"]) > int(SCHEMA_VERSION):
        raise BackupError(
            f"backup {backup.name} has schema v{checked['schema_version']}, newer than"
            f" this version's v{SCHEMA_VERSION}; update treeeeeeeeeeeello first"
        )
    with sync_lock(config.data_dir):
        return _restore(config, backup, checked, progress)


def _restore(
    config: AppConfig, backup: Backup, checked: dict[str, Any], progress: Progress
) -> dict[str, Any]:
    db, live_files = config.db_path.resolve(), config.attachments_dir.resolve()
    # Each stage is on the same disk as what it replaces, so every swap is a rename.
    tag = f".restore-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    stage, files_stage = db.parent / tag, live_files / tag
    made_files_dir = not live_files.exists()
    swap = _Swap([])
    live: sqlite3.Connection | None = None
    damage: str | None = None
    safety: Backup | None = None
    keep_stage = False
    try:
        if db.exists():
            progress("backing up the current store")
            try:
                live = _claim(db)
                safety = create(config, SAFETY, progress=progress, source=live)
            except (DamagedStore, sqlite3.DatabaseError) as exc:
                damage = str(exc)  # a store to be replaced may well be broken
                if live is not None:
                    live.close()
                    live = None
                safety = _keep_damaged(config, damage, progress)

        _need_space(
            db.parent,
            _store_size(backup.store) + backup.attachment_bytes,
            "the restored files",
        )
        stage.mkdir()
        progress("preparing the restored store")
        staged = stage / "new.sqlite3"
        with (
            closing(_open(backup.store)) as src,
            closing(sqlite3.connect(staged)) as out,
        ):
            src.backup(out)
        _settle(staged)
        source = backup.path / "attachments"
        changed, same = [], 0
        if source.is_dir():
            files_stage.mkdir(parents=True)
            changed, same = _stage_attachments(
                source, live_files, files_stage, progress
            )

        _refuse_if_serving(config)  # one may have started since
        progress("putting the restored files in place")
        if live is not None:
            # Held until now, so nothing was written since the safety backup.
            live.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            live.close()
            live = None
        for relative in changed:
            swap.replace(
                files_stage / "new" / relative,
                live_files / relative,
                files_stage / "old" / relative,
            )
        # An old write-ahead log next to a new store would be replayed into it.
        for suffix in SIDE_FILES:
            side = Path(f"{db}{suffix}")
            if side.exists():
                swap.aside(side, stage / "old" / side.name)
        swap.replace(staged, db, stage / "old" / db.name)
        swap.undo.append(lambda: _remove_side_files(db))
        _flush(db.parent)

        _check_restored(db, live_files, source, checked["tables"], progress)
    except BaseException as exc:
        if live is not None:
            live.close()
        try:
            swap.roll_back()
        except OSError as undo:
            keep_stage = True
            raise BackupError(
                f"restoring failed ({exc}) and so did putting the original back ({undo});"
                f" its files are in {stage / 'old'} and {files_stage / 'old'}, and there"
                f" is a safety backup in {folder(config)}"
            ) from exc
        raise
    finally:
        if not keep_stage:
            shutil.rmtree(stage, ignore_errors=True)
            shutil.rmtree(files_stage, ignore_errors=True)
            if made_files_dir and live_files.is_dir() and not any(live_files.iterdir()):
                live_files.rmdir()
    return {
        "restored": backup.name,
        "created_at": backup.created_at,
        "schema_version": checked["schema_version"],
        "safety_backup": safety.name if safety else None,
        "previous_store_damaged": damage,
        "attachments_restored": len(changed),
        "attachments_unchanged": same,
    }


def _remove_side_files(db: Path) -> None:
    for suffix in SIDE_FILES:
        Path(f"{db}{suffix}").unlink(missing_ok=True)


def _check_restored(
    db: Path,
    live_files: Path,
    source: Path,
    tables: dict[str, int],
    progress: Progress,
) -> None:
    progress("checking the restored store")
    with closing(_open(db)) as conn:
        check = [r[0] for r in conn.execute("PRAGMA quick_check")]
        found = _tables(conn)
    if check != ["ok"] or found != tables:
        raise BackupError("the restored store does not match the backup")
    for path in source.rglob("*") if source.is_dir() else ():
        there = live_files / path.relative_to(source)
        if path.is_file() and (
            not there.is_file() or there.stat().st_size != path.stat().st_size
        ):
            raise BackupError(f"attachment {there} does not match the backup")
