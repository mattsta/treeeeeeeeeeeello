"""Sources in the store (Trello and every imported one), and uploads for importing
from the web UI. Uploads are kept under <data_dir>/imports/<id>/ with a meta.json
(what adapter, which options, when), so any past import can be run again."""

from __future__ import annotations

import json
import re
import sqlite3
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

MAX_UPLOAD_BYTES = 50 * 1024 * 1024


class UploadError(ValueError):
    pass


def sources(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """One row per source: Trello (synced) and each imported source key."""
    rows = conn.execute("""
        SELECT coalesce(json_extract(b.raw, '$."$source".key'), 'trello') AS key,
               coalesce(json_extract(b.raw, '$."$source".name'), 'Trello') AS name,
               coalesce(json_extract(b.raw, '$."$source".system'), 'trello') AS system,
               count(*) AS boards,
               sum((SELECT count(*) FROM eff_cards c WHERE c.board_id = b.id AND c.is_open = 1)) AS open_cards,
               json_group_array(json_object('id', b.id, 'name', b.name)) AS board_list
        FROM boards b WHERE b.deleted = 0 GROUP BY key ORDER BY key != 'trello', name""").fetchall()
    out = []
    for r in rows:
        run = (
            conn.execute(
                "SELECT * FROM sync_runs WHERE workspace = ? ORDER BY id DESC LIMIT 1",
                (f"import:{r['key']}",),
            ).fetchone()
            if r["key"] != "trello"
            else conn.execute(
                "SELECT * FROM sync_runs WHERE workspace NOT LIKE 'import:%' ORDER BY id DESC LIMIT 1"
            ).fetchone()
        )
        out.append(
            {
                "key": r["key"],
                "name": r["name"],
                "system": r["system"],
                "boards": r["boards"],
                "open_cards": r["open_cards"] or 0,
                "board_list": sorted(
                    json.loads(r["board_list"]), key=lambda b: b["name"].lower()
                ),
                "last_run": dict(run) if run else None,
            }
        )
    return out


def save_upload(
    data_dir: Path, filename: str, payload: bytes, adapter: str, options: dict[str, str]
) -> dict[str, Any]:
    """Keep an uploaded file (a .zip is unpacked, refusing paths that escape its
    folder) and record how it is to be converted."""
    if len(payload) > MAX_UPLOAD_BYTES:
        raise UploadError(
            f"the file is {len(payload) // 1_000_000} MB; the limit is {MAX_UPLOAD_BYTES // 1_000_000} MB"
        )
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(filename or "upload").name) or "upload"
    upload_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f") + "-" + name[:40]
    folder = data_dir / "imports" / upload_id
    folder.mkdir(parents=True)
    path = folder / name
    path.write_bytes(payload)
    if name.lower().endswith(".zip"):
        root = folder / "unpacked"
        with zipfile.ZipFile(path) as archive:
            for member in archive.infolist():
                target = (root / member.filename).resolve()
                if root.resolve() not in target.parents and target != root.resolve():
                    raise UploadError(
                        f"refusing {member.filename!r}: it would land outside the upload folder"
                    )
            archive.extractall(root)
        path = root
    meta = {
        "id": upload_id,
        "file": name,
        "input": str(path.relative_to(folder)),
        "adapter": adapter,
        "options": options,
        "uploaded_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    (folder / "meta.json").write_text(json.dumps(meta, indent=2))
    return meta


def upload(data_dir: Path, upload_id: str) -> tuple[dict[str, Any], Path]:
    """(meta, the path to convert) of a kept upload."""
    if not re.fullmatch(r"[A-Za-z0-9._-]+", upload_id):
        raise UploadError("bad upload id")
    folder = data_dir / "imports" / upload_id
    meta = json.loads((folder / "meta.json").read_text())
    path = folder / meta["input"]
    if (
        meta["adapter"] == "tix" and path.is_dir()
    ):  # an unpacked zip: its (one) TIX document
        docs = sorted(path.rglob("*.tix.json")) or sorted(path.rglob("*.json"))
        if not docs:
            raise UploadError("the zip has no .tix.json document")
        path = docs[0]
    return meta, path


def uploads(data_dir: Path, limit: int = 20) -> list[dict[str, Any]]:
    folder = data_dir / "imports"
    metas = []
    for meta_file in (
        sorted(folder.glob("*/meta.json"), reverse=True)[:limit]
        if folder.exists()
        else []
    ):
        try:
            metas.append(json.loads(meta_file.read_text()))
        except OSError, ValueError:
            continue
    return metas
