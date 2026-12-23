"""Backups: complete or absent, pruned only when that is safe, restored or left alone."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from pathlib import Path

import pytest

from treeeeeeeeeeeello import backups, procs
from treeeeeeeeeeeello.config import DB_FILENAME, AppConfig
from treeeeeeeeeeeello.local import LocalLayer
from treeeeeeeeeeeello.store import Store, SyncBusy, backup_to

from .conftest import cli
from .test_report import seed


@pytest.fixture
def config(tmp_path: Path) -> AppConfig:
    cfg = AppConfig(path=None, data_dir=tmp_path / "data")
    with Store(cfg.db_path) as store:
        LocalLayer(store.conn, actor="test")
        seed(store.conn)
        store.conn.commit()
    write(cfg, "c1/a1/notes.md", "first version")
    write(cfg, "c1/a2/photo.png", "pixels")
    return cfg


def write(config: AppConfig, relative: str, text: str) -> None:
    path = config.attachments_dir / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def rename_card(config: AppConfig, name: str) -> None:
    with Store(config.db_path) as store:
        store.conn.execute("UPDATE cards SET name = ? WHERE id = 'c1'", (name,))
        store.conn.commit()


def card(config: AppConfig) -> str:
    conn = sqlite3.connect(config.db_path)
    try:
        return conn.execute("SELECT name FROM cards WHERE id = 'c1'").fetchone()[0]
    finally:
        conn.close()


def files(config: AppConfig) -> dict[str, str]:
    root = config.attachments_dir
    return {
        str(p.relative_to(root)): p.read_text() for p in root.rglob("*") if p.is_file()
    }


def leftovers(config: AppConfig) -> list[str]:
    return [
        p.name for p in config.data_dir.rglob(".*") if p.name.startswith((".r", ".p"))
    ]


def scheduled(config: AppConfig, day: int) -> backups.Backup:
    """A scheduled backup made on that day of the month."""
    made = backups.create(config, backups.SCHEDULED, name=f"day-{day:02}")
    path = made.path / backups.MANIFEST
    manifest = json.loads(path.read_text())
    path.write_text(
        json.dumps({**manifest, "created_at": f"2026-01-{day:02}T00:00:00Z"})
    )
    return backups.find(config, made.name)


def spoil(backup: backups.Backup) -> None:
    conn = sqlite3.connect(backup.store)
    conn.execute("DELETE FROM check_items")
    conn.commit()
    conn.close()


# --- making, listing, verifying ----------------------------------------------------------


def test_create_list_and_verify(config: AppConfig) -> None:
    made = backups.create(config)
    assert [b.name for b in backups.list_backups(config)] == [made.name]
    assert (made.kind, made.attachments, made.damaged) == ("manual", 2, None)
    assert made.schema_version and made.size > made.store_bytes > 0
    assert made.manifest["tables"]["cards"] == 8
    before = sorted(p.name for p in made.path.iterdir())
    assert backups.verify(made)["ok"]
    assert sorted(p.name for p in made.path.iterdir()) == before  # no -wal, no -shm
    assert not leftovers(config)


def test_same_second_backups_get_their_own_names(config: AppConfig) -> None:
    names = [backups.create(config, name="same").name for _ in range(3)]
    assert names == ["same", "same-2", "same-3"]


def test_backups_without_a_manifest_are_listed(config: AppConfig) -> None:
    backup_to(
        config.db_path, config.attachments_dir, backups.folder(config) / "by-hand"
    )
    (backup,) = backups.list_backups(config)
    assert (backup.name, backup.kind, backup.attachments) == ("by-hand", "unknown", 2)
    checked = backups.verify(backup)
    assert checked["ok"] and "no manifest" in checked["notes"][0]


def test_an_unusable_manifest_counts_as_none(config: AppConfig) -> None:
    made = backups.create(config, backups.SCHEDULED)
    for text in ("{", "[]", '{"kind": "scheduled"}'):
        (made.path / backups.MANIFEST).write_text(text)
        assert backups.find(config, made.name).kind == "unknown"


def test_verify_finds_what_changed(config: AppConfig) -> None:
    made = backups.create(config)
    (made.path / "attachments/c1/a2/photo.png").unlink()
    spoil(made)
    problems = " ".join(backups.verify(made)["problems"])
    assert (
        "table check_items: 0 rows" in problems and "attachments: 1 files" in problems
    )
    made.store.write_bytes(b"not a database at all" * 100)
    assert "cannot be read" in backups.verify(made)["problems"][0]


def test_an_empty_database_is_not_a_backup(config: AppConfig) -> None:
    path = backups.folder(config) / "empty"
    path.mkdir(parents=True)
    (path / DB_FILENAME).touch()
    assert not backups.verify(backups.find(config, "empty"))["ok"]


def test_no_space_means_no_backup(config: AppConfig, monkeypatch) -> None:
    usage = shutil.disk_usage(config.data_dir)._replace(free=1000)
    monkeypatch.setattr(backups.shutil, "disk_usage", lambda _path: usage)
    with pytest.raises(backups.BackupError, match="not enough free disk"):
        backups.create(config)
    assert backups.list_backups(config) == [] and not leftovers(config)


def test_a_failed_backup_leaves_nothing(config: AppConfig, monkeypatch) -> None:
    def full(*_args, **_kw):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("treeeeeeeeeeeello.store.shutil.copy2", full)
    with pytest.raises((OSError, shutil.Error)):
        backups.create(config)
    assert list(backups.folder(config).iterdir()) == []


def test_leftovers_of_a_dead_process_are_cleared(config: AppConfig) -> None:
    root = backups.folder(config)
    dead, mine = root / ".partial-99999999-x", root / f".partial-{os.getpid()}-x"
    for path in (dead, mine):
        path.mkdir(parents=True)
    assert backups.list_backups(config) == []
    backups.create(config)
    assert not dead.exists() and mine.exists()


def test_a_damaged_store_is_not_backed_up_as_good(config: AppConfig) -> None:
    config.db_path.write_bytes(b"garbage" * 1000)
    with pytest.raises((backups.DamagedStore, sqlite3.DatabaseError)):
        backups.create(config)
    assert list(backups.folder(config).iterdir()) == []


# --- pruning ---------------------------------------------------------------------------


def test_prune_removes_only_old_scheduled_backups(config: AppConfig) -> None:
    for day in (1, 2, 3, 4):
        scheduled(config, day)
    manual = backups.create(config, name="mine")
    backups.create(config, backups.SAFETY, name="safety")
    backup_to(config.db_path, None, backups.folder(config) / "by-hand")
    os.rename(backups.folder(config) / "day-01", backups.folder(config) / "keep-me")
    assert [b.name for b in backups.to_prune(config, 2)[0]] == ["day-02"]
    assert backups.prune(config, 2) == ["day-02"]
    left = {b.name for b in backups.list_backups(config)}
    assert left == {"day-03", "day-04", "keep-me", manual.name, "safety", "by-hand"}
    assert not leftovers(config)


def test_prune_spares_the_newest_good_backup(config: AppConfig) -> None:
    made = [scheduled(config, day) for day in (1, 2, 3, 4)]
    for backup in made[2:]:
        spoil(backup)
    old, spared = backups.to_prune(config, 1)
    assert spared == "day-02" and [b.name for b in old] == ["day-03", "day-01"]
    for backup in made[:2]:
        spoil(backup)
    assert backups.to_prune(config, 1) == ([], None)  # none is good: delete none


def test_prune_deletes_only_what_was_agreed_to(config: AppConfig) -> None:
    for day in (1, 2, 3):
        scheduled(config, day)
    assert backups.prune(config, 1, only={"day-01", "day-03"}) == ["day-01"]
    with pytest.raises(backups.BackupError):
        backups.prune(config, 0)


# --- restoring -------------------------------------------------------------------------


def test_restore_brings_back_the_store_and_files(config: AppConfig) -> None:
    made = backups.create(config)
    rename_card(config, "changed later")
    write(config, "c1/a1/notes.md", "second version")
    write(config, "c2/a3/new.txt", "added later")
    (config.attachments_dir / "c1/a2/photo.png").unlink()

    result = backups.restore(config, made.name)
    assert card(config) == "card c1"
    assert files(config) == {
        "c1/a1/notes.md": "first version",
        "c1/a2/photo.png": "pixels",
        "c2/a3/new.txt": "added later",  # extra files stay
    }
    assert result["attachments_restored"] == 2 and not leftovers(config)

    # The safety backup undoes the restore.
    safety = backups.find(config, result["safety_backup"])
    assert safety.kind == backups.SAFETY and backups.verify(safety)["ok"]
    backups.restore(config, safety.name)
    assert card(config) == "changed later"
    assert files(config)["c1/a1/notes.md"] == "second version"


def test_restore_ignores_the_old_write_ahead_log(config: AppConfig) -> None:
    """Changes still in -wal (its writer died) go to the safety backup, not the result."""
    made = backups.create(config)
    writer = sqlite3.connect(config.db_path)
    writer.execute("PRAGMA wal_autocheckpoint = 0")
    writer.execute("UPDATE cards SET name = 'only in the log' WHERE id = 'c1'")
    writer.commit()
    crashed = config.data_dir / "crashed"
    crashed.mkdir()
    names = [f"{DB_FILENAME}{suffix}" for suffix in ("", "-wal", "-shm")]
    for name in names:
        shutil.copy2(config.data_dir / name, crashed / name)
    writer.close()
    for name in names:
        shutil.copy2(crashed / name, config.data_dir / name)
    assert (config.data_dir / names[1]).stat().st_size > 0

    result = backups.restore(config, made.name)
    assert card(config) == "card c1"
    backups.restore(config, result["safety_backup"])
    assert card(config) == "only in the log"


def test_restore_onto_no_store(config: AppConfig, tmp_path: Path) -> None:
    made = backups.create(config)
    fresh = AppConfig(path=None, data_dir=tmp_path / "fresh")
    result = backups.restore(fresh, str(made.path))
    assert result["safety_backup"] is None and card(fresh) == "card c1"
    assert len(files(fresh)) == 2


def test_restore_over_a_damaged_store_keeps_its_files(config: AppConfig) -> None:
    made = backups.create(config)
    garbage = b"garbage" * 1000
    config.db_path.write_bytes(garbage)
    Path(f"{config.db_path}-wal").write_bytes(b"old log")
    result = backups.restore(config, made.name)
    assert card(config) == "card c1" and result["previous_store_damaged"]
    safety = backups.find(config, result["safety_backup"])
    assert safety.store.read_bytes() == garbage and safety.damaged
    assert Path(f"{safety.store}-wal").read_bytes() == b"old log"
    with pytest.raises(backups.BackupError, match="not good"):
        backups.restore(config, safety.name)


def untouched(config: AppConfig, name: str, match: str, error=backups.BackupError):
    """Restoring fails, and store and files are as they were."""
    rename_card(config, "the original")
    write(config, "c1/a1/notes.md", "the original")
    before = files(config)
    with pytest.raises(error, match=match):
        backups.restore(config, name)
    assert card(config) == "the original" and files(config) == before
    assert not leftovers(config)
    with Store(config.db_path) as store:  # still writable, nothing holds it
        assert store.conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"


def test_restore_refuses_a_bad_backup(config: AppConfig) -> None:
    made = backups.create(config)
    spoil(made)
    untouched(config, made.name, "not good, nothing was changed")
    assert len(backups.list_backups(config)) == 1


def test_restore_refuses_a_newer_schema(config: AppConfig) -> None:
    made = backups.create(config)
    conn = sqlite3.connect(made.store)
    conn.execute("UPDATE meta SET value = '9999' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()
    untouched(config, made.name, "newer than")


def test_restore_refuses_while_a_server_runs(config: AppConfig) -> None:
    made = backups.create(config)
    procs.register_self("web:test", "web", data_dir=config.data_dir)
    try:
        untouched(config, made.name, "procs stop web:test")
    finally:
        procs.forget("web:test")


def test_restore_refuses_during_a_sync(config: AppConfig) -> None:
    made = backups.create(config)
    with backups.sync_lock(config.data_dir):
        untouched(config, made.name, "running", SyncBusy)
    with Store(config.db_path) as store, store.sync_lock():  # the same lock
        untouched(config, made.name, "running", SyncBusy)


def test_restore_refuses_while_the_store_is_open(config: AppConfig) -> None:
    made = backups.create(config)
    with Store(config.db_path) as store:
        store.conn.execute("SELECT count(*) FROM cards").fetchone()
        untouched(config, made.name, "another program")


def test_restore_without_room_for_the_safety_backup(
    config: AppConfig, monkeypatch
) -> None:
    made = backups.create(config)
    usage = shutil.disk_usage(config.data_dir)._replace(free=1000)
    monkeypatch.setattr(backups.shutil, "disk_usage", lambda _path: usage)
    untouched(config, made.name, "not enough free disk")


@pytest.mark.parametrize("fail_at", [1, 2, 3, 4])
def test_a_failing_swap_puts_everything_back(
    config: AppConfig, monkeypatch, fail_at: int
) -> None:
    """Every rename in turn fails: two files, the store, and then the check."""
    made = backups.create(config)
    rename_card(config, "x")
    write(config, "c1/a1/notes.md", "changed")
    (config.attachments_dir / "c1/a2/photo.png").unlink()
    real, calls = os.replace, 0

    def replace(src, dst):
        nonlocal calls
        if "new" in Path(src).name or "/new/" in str(src):
            calls += 1
            if calls == fail_at:
                raise OSError("the disk went away")
        real(src, dst)

    if fail_at == 4:

        def wrong(*_args):
            raise backups.BackupError("the disk went away")

        monkeypatch.setattr(backups, "_check_restored", wrong)
    monkeypatch.setattr(backups.os, "replace", replace)
    untouched(config, made.name, "the disk went away", Exception)
    assert calls == min(fail_at, 3)


def test_when_even_undoing_fails_the_originals_are_kept(
    config: AppConfig, monkeypatch
) -> None:
    made = backups.create(config)
    rename_card(config, "the original")

    def wrong(*_args):
        monkeypatch.setattr(backups.os, "replace", broken)
        raise backups.BackupError("bad result")

    def broken(*_args):
        raise OSError("read-only file system")

    monkeypatch.setattr(backups, "_check_restored", wrong)
    with pytest.raises(backups.BackupError, match="so did putting the original back"):
        backups.restore(config, made.name)
    (old,) = config.data_dir.glob(f".restore-*/old/{DB_FILENAME}")
    conn = sqlite3.connect(old)
    name = conn.execute("SELECT name FROM cards WHERE id = 'c1'").fetchone()[0]
    conn.close()
    assert name == "the original"


# --- command line ------------------------------------------------------------------------


def test_command_line(config: AppConfig, tmp_path: Path) -> None:
    settings = tmp_path / "c.toml"
    settings.write_text("")

    def run(*args: str, ok: bool = True):
        done = cli(*args, config=settings, data_dir=config.data_dir)
        assert done.returncode == (0 if ok else 1), done.stdout + done.stderr
        assert "Traceback" not in done.stderr
        return done

    made = json.loads(run("backups", "create", "--json").stdout)
    assert [b["name"] for b in json.loads(run("backups", "list", "--json").stdout)] == [
        made["name"]
    ]
    assert json.loads(run("backups", "verify", "--json").stdout)[0]["ok"] is True
    assert "[schedule] backup_keep" in run("backups", "prune", ok=False).stderr
    run("backups", "restore", "nope", "--yes", ok=False)

    rename_card(config, "later")
    refused = run("backups", "restore", made["name"], ok=False)  # no answer: no
    assert "Replace" in refused.stderr and card(config) == "later"
    run("backups", "restore", made["name"], "--yes", "--json")
    assert card(config) == "card c1"

    for day in (1, 2):
        scheduled(config, day)
    asked = run("backups", "prune", "--keep", "1", ok=False)
    assert "day-01  2026" in asked.stderr and "day-02  2026" not in asked.stderr
    pruned = json.loads(run("backups", "prune", "--keep=1", "--yes", "--json").stdout)
    assert pruned["deleted"] == ["day-01"]

    run("backup", str(tmp_path / "copy"))  # the old command, unchanged
    assert not (tmp_path / "copy" / backups.MANIFEST).exists()
    run("backups", "verify", str(tmp_path / "copy"))
