"""Exports: the documents `export` and `interchange export` write, and the ones
built from the web UI, kept to download under <data_dir>/exports/<id>/.

A kept export is one file (JSON, or a .zip when stored attachment files go with
it) and a meta.json written last, so a folder without one is unfinished. The file's
name on disk is fixed and an id is checked before it is used, so a request only
ever names an export, never a path."""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import uuid
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .. import query
from . import exporter

EXPORT_ID = re.compile(r"\d{8}T\d{6}-[0-9a-f]{12}")
KEY = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")  # as in schema.json: source.key

Progress = Callable[..., None]


class ExportError(ValueError):
    pass


def choose_boards(
    conn: sqlite3.Connection, boards: list[str] | None, workspace: str | None
) -> list[str]:
    """Ids of these boards (any ref form) and of every open board of a workspace (by id)."""
    ids: list[str] = []
    for ref in boards or []:
        ids += query.board_scope(conn, ref) or []
    if workspace:
        ids += [
            r[0]
            for r in conn.execute(
                "SELECT id FROM boards WHERE workspace_id = ? AND closed = 0 AND deleted = 0",
                (workspace,),
            )
        ]
    return list(dict.fromkeys(ids))


def store_text(conn: sqlite3.Connection, progress: Progress | None = None) -> str:
    """The whole store's current state, as `export` writes it."""
    return json.dumps(query.export_state(conn, progress), indent=2, default=str)


def tix_text(doc: dict[str, Any]) -> str:
    """A TIX document, as `interchange export` writes it."""
    return json.dumps(doc, indent=1, ensure_ascii=False)


def build(
    conn: sqlite3.Connection,
    data_dir: Path,
    board_ids: list[str] | None,
    name: str,
    key: str = "export",
    local_edits: bool = True,
    files: bool = True,
    progress: Progress = lambda *_: None,
) -> dict[str, Any]:
    """Build and keep one export; returns its meta. `board_ids` None is the whole
    store as JSON, otherwise those boards as TIX. `name` is what to call it."""
    if not KEY.fullmatch(key):
        raise ExportError(
            f"bad source key {key!r}: lowercase letters, digits and dashes, at most 32"
        )
    now = datetime.now(UTC)
    export_id = f"{now:%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:12]}"
    folder = data_dir / "exports" / export_id
    work = folder / "work"
    work.mkdir(parents=True)
    stem = re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-").lower()[:60] or "export"
    try:
        conn.execute("BEGIN")  # one snapshot, whatever a sync writes meanwhile
        if board_ids is None:
            target, filename = folder / "export.json", f"{stem}.json"
            target.write_text(store_text(conn, progress))
        else:
            doc = exporter.export(
                conn,
                board_ids,
                key=key,
                local_edits=local_edits,
                files_dir=work if files else None,
                progress=progress,
            )
            document = work / f"{stem}.tix.json"
            document.write_text(tix_text(doc) + "\n")
            packed = sorted(p for p in work.rglob("*") if p.is_file())
            if len(packed) > 1:
                target, filename = folder / "export.zip", f"{stem}.tix.zip"
                with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
                    for i, path in enumerate(packed):
                        progress("packing files", i, len(packed))
                        archive.write(path, path.relative_to(work))
            else:
                target, filename = folder / "export.json", document.name
                document.replace(target)
        shutil.rmtree(work)
        meta = {
            "id": export_id,
            "name": name,
            "format": "json" if board_ids is None else "tix",
            "file": target.name,
            "filename": filename,
            "bytes": target.stat().st_size,
            "created_at": f"{now:%Y-%m-%dT%H:%M:%SZ}",
        }
        (folder / "meta.json").write_text(json.dumps(meta, indent=2))
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    finally:
        conn.rollback()
    return meta


def _folder(data_dir: Path, export_id: str) -> Path:
    folder = data_dir / "exports" / export_id
    if not EXPORT_ID.fullmatch(export_id) or not (folder / "meta.json").is_file():
        raise LookupError(f"no export {export_id!r}")
    return folder


def get(data_dir: Path, export_id: str) -> tuple[dict[str, Any], Path]:
    """(meta, the file to send) of a kept export."""
    folder = _folder(data_dir, export_id)
    meta = json.loads((folder / "meta.json").read_text())
    path = folder / ("export.zip" if meta["file"] == "export.zip" else "export.json")
    if not path.is_file():
        raise LookupError(f"the file of export {export_id!r} is gone from disk")
    return meta, path


def kept(data_dir: Path) -> list[dict[str, Any]]:
    """Every finished export, newest first."""
    out = []
    for meta_file in sorted((data_dir / "exports").glob("*/meta.json"), reverse=True):
        try:
            out.append(get(data_dir, meta_file.parent.name)[0])
        except LookupError, OSError, ValueError:
            continue
    return out


def delete(data_dir: Path, export_id: str) -> None:
    shutil.rmtree(_folder(data_dir, export_id))
