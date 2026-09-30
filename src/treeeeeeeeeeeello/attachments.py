"""Locally stored attachment files: lookup, classification, and safe reading.

Files live under `<data_dir>/attachments/…` and are recorded in the
`attachment_files` ledger table (see sync.py). Nothing here touches Trello.
"""

from __future__ import annotations

import mimetypes
import sqlite3
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

MAX_INLINE_TEXT_BYTES = 2_000_000

MARKDOWN_EXTS = {".md", ".markdown", ".mdown", ".mkd"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".avif"}
TEXT_EXTS = {
    ".txt",
    ".log",
    ".csv",
    ".tsv",
    ".json",
    ".jsonl",
    ".yaml",
    ".yml",
    ".toml",
    ".ini",
    ".cfg",
    ".xml",
    ".html",
    ".htm",
    ".css",
    ".scss",
    ".js",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".jsx",
    ".py",
    ".rb",
    ".go",
    ".rs",
    ".java",
    ".kt",
    ".c",
    ".h",
    ".cc",
    ".cpp",
    ".hpp",
    ".cs",
    ".swift",
    ".sh",
    ".bash",
    ".zsh",
    ".fish",
    ".sql",
    ".lua",
    ".pl",
    ".php",
    ".r",
    ".ex",
    ".exs",
    ".erl",
    ".hs",
    ".ml",
    ".clj",
    ".el",
    ".vim",
    ".diff",
    ".patch",
    ".tex",
    ".rst",
    ".org",
    ".svg",
    ".graphql",
    ".proto",
    ".tf",
    ".nix",
}
# Served as text/plain with a sandbox CSP: these could otherwise run script in our origin.
ACTIVE_EXTS = {".html", ".htm", ".svg", ".xml", ".js", ".mjs", ".cjs", ".xhtml"}


@dataclass(frozen=True)
class Attachment:
    id: str
    card_id: str
    name: str
    mime_type: str | None
    bytes: int | None
    trello_url: str | None
    local_path: str | None  # relative to the data dir
    kind: str  # markdown | image | pdf | text | binary

    @property
    def ext(self) -> str:
        return PurePosixPath(self.name).suffix.lower()

    @property
    def is_local(self) -> bool:
        return self.local_path is not None


def classify(name: str, mime_type: str | None) -> str:
    ext = PurePosixPath(name or "").suffix.lower()
    mime = (mime_type or "").lower()
    if ext in MARKDOWN_EXTS or mime == "text/markdown":
        return "markdown"
    if ext in IMAGE_EXTS or (mime.startswith("image/") and mime != "image/svg+xml"):
        return "image"
    if ext == ".pdf" or mime == "application/pdf":
        return "pdf"
    if (
        ext in TEXT_EXTS
        or mime.startswith("text/")
        or mime in ("application/json", "application/xml")
    ):
        return "text"
    return "binary"


def _from_row(row: sqlite3.Row) -> Attachment:
    return Attachment(
        id=row["id"],
        card_id=row["card_id"],
        name=row["name"] or row["id"],
        mime_type=row["mime_type"],
        bytes=row["bytes"],
        trello_url=row["url"],
        local_path=row["local_path"],
        kind=classify(row["name"] or "", row["mime_type"]),
    )


_SELECT = (
    "SELECT a.id, a.card_id, a.name, a.mime_type, a.bytes, a.url, f.local_path"
    " FROM attachments a LEFT JOIN attachment_files f ON f.attachment_id = a.id"
)


def get(conn: sqlite3.Connection, attachment_id: str) -> Attachment:
    row = conn.execute(f"{_SELECT} WHERE a.id = ?", (attachment_id,)).fetchone()
    if row is None:
        raise LookupError(f"no attachment {attachment_id!r}")
    return _from_row(row)


def for_card(conn: sqlite3.Connection, card_id: str) -> list[Attachment]:
    return [
        _from_row(r)
        for r in conn.execute(
            f"{_SELECT} WHERE a.card_id = ? ORDER BY a.date, a.id", (card_id,)
        )
    ]


def inventory(conn: sqlite3.Connection, missing_only: bool = False) -> list[dict]:
    """Every uploaded attachment with its local state: stored, missing, or
    failed (missing with recorded download errors; latest error included)."""
    rows = conn.execute(
        "SELECT a.id, a.name, a.bytes, b.name AS board, c.short_link AS card,"
        " f.local_path, f.downloaded_at,"
        " (SELECT count(*) FROM attachment_errors e WHERE e.attachment_id = a.id) AS errors,"
        " (SELECT e.error FROM attachment_errors e WHERE e.attachment_id = a.id ORDER BY e.id DESC LIMIT 1)"
        "   AS last_error"
        " FROM attachments a JOIN cards c ON c.id = a.card_id JOIN boards b ON b.id = c.board_id"
        " LEFT JOIN attachment_files f ON f.attachment_id = a.id"
        " WHERE a.is_upload = 1 ORDER BY b.name, a.date"
    ).fetchall()
    out = []
    for r in rows:
        state = (
            "stored" if r["local_path"] else ("failed" if r["errors"] else "missing")
        )
        if missing_only and state == "stored":
            continue
        out.append({"state": state, **dict(r)})
    return out


def local_file(data_dir: Path, attachment: Attachment) -> Path:
    """Absolute path of the stored file, confined to the data dir."""
    if attachment.local_path is None:
        raise FileNotFoundError(f"{attachment.name} is not stored locally")
    root = data_dir.resolve()
    path = (root / attachment.local_path).resolve()
    if not path.is_relative_to(root):
        raise PermissionError(
            f"refusing path outside the data dir: {attachment.local_path}"
        )
    if not path.is_file():
        raise FileNotFoundError(
            f"{attachment.local_path} is recorded but missing on disk"
        )
    return path


def read_text(path: Path) -> str:
    if path.stat().st_size > MAX_INLINE_TEXT_BYTES:
        raise ValueError(
            f"file is larger than {MAX_INLINE_TEXT_BYTES // 1_000_000} MB; open it directly"
        )
    return path.read_bytes().decode("utf-8", errors="replace")


def serve_type(attachment: Attachment) -> tuple[str, bool]:
    """(content type, sandboxed) for serving the raw file inline."""
    if attachment.ext in ACTIVE_EXTS:
        return "text/plain; charset=utf-8", True
    if attachment.kind in ("markdown", "text"):
        return "text/plain; charset=utf-8", False
    guessed = attachment.mime_type or mimetypes.guess_type(attachment.name)[0]
    return guessed or "application/octet-stream", False
