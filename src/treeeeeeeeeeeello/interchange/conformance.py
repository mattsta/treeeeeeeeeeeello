"""Conformance check for an adapter: everything an adapter must get right, run
against a real input in a throwaway store. Used by `interchange check`.

    convert        the adapter runs on the input
    valid          the document passes the schema and reference checks
    deterministic  converting again gives the identical document
    import         it imports into an empty store (counts per kind)
    idempotent     importing it again writes nothing
    rebuild        rebuilding from the ledger reproduces the same tables
    round trip     export → import into another store keeps boards, lists, cards
    pages          (optional) every page of a server on that store renders
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from ..local import LocalLayer
from ..store import Store
from . import exporter, importer
from .adapters import Adapter
from .validate import check as check_document

TABLES = (
    "boards",
    "lists",
    "cards",
    "labels",
    "checklists",
    "check_items",
    "actions",
    "attachments",
)


@dataclass
class Step:
    name: str
    ok: bool
    detail: str


@dataclass
class Result:
    steps: list[Step] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(s.ok for s in self.steps)


def _store(root: Path, name: str) -> Store:
    store = Store(root / name / "treeeeeeeeeeeello.sqlite3")
    LocalLayer(store.conn, actor="check")
    return store


def _snapshot(conn: sqlite3.Connection) -> dict[str, list[tuple]]:
    return {
        t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY id")]
        for t in TABLES
    }


def _content(conn: sqlite3.Connection) -> list[tuple]:
    return sorted(
        (r[0], r[1] or "", r[2] or "")
        for r in conn.execute(
            "SELECT c.name, l.name, b.name FROM eff_cards c LEFT JOIN lists l ON l.id = c.list_id"
            " LEFT JOIN boards b ON b.id = c.board_id"
        )
    )


def run(
    adapter: Adapter,
    path: Path,
    options: dict[str, str],
    workdir: Path | None = None,
    pages: Callable[[Path], list[str]] | None = None,
    progress: Callable[..., None] | None = None,
) -> Result:
    """Run every step (stopping at the first one later steps depend on). `progress`
    hears about each finished step."""
    result = Result()
    total = 7 if pages is None else 8

    def add(step: Step) -> None:
        result.steps.append(step)
        if progress:
            mark = "✓" if step.ok else "✗"
            progress(f"{mark} {step.name}: {step.detail}", len(result.steps), total)

    base = path if path.is_dir() else path.parent
    try:
        doc = adapter.convert(path, options)
    except Exception as exc:  # noqa: BLE001 - the report names it
        add(Step("convert", False, f"{type(exc).__name__}: {exc}"))
        return result
    boards = doc.get("boards", [])
    add(
        Step(
            "convert",
            True,
            f"{len(boards)} board(s), {sum(len(b.get('cards', [])) for b in boards)} card(s)",
        )
    )
    result.warnings += [
        str(w) for w in (doc.get("source", {}).get("x") or {}).get("warnings", [])
    ]

    problems = check_document(doc, base)
    errors = [str(p) for p in problems if p.level == "error"]
    result.warnings += [str(p) for p in problems if p.level == "warning"]
    add(Step("valid", not errors, "; ".join(errors[:5]) or "schema and references OK"))
    if errors:
        return result

    try:
        again = adapter.convert(path, options)
    except Exception as exc:  # noqa: BLE001
        again = {"error": str(exc)}
    same = json.dumps(again, sort_keys=True) == json.dumps(doc, sort_keys=True)
    add(
        Step(
            "deterministic",
            same,
            "the same document twice"
            if same
            else "a second conversion differs: ids or order depend on something other than the input",
        )
    )

    with tempfile.TemporaryDirectory(dir=workdir) as tmp:
        root = Path(tmp)
        store = _store(root, "first")
        try:
            first = importer.import_document(store, doc, store.path.parent, base)
        except Exception as exc:  # noqa: BLE001
            add(Step("import", False, f"{type(exc).__name__}: {exc}"))
            return result
        counts = {
            t: store.conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
            for t in TABLES
        }
        add(
            Step(
                "import",
                counts["cards"] > 0 or not any(b.get("cards") for b in boards),
                ", ".join(f"{n} {t}" for t, n in counts.items() if n),
            )
        )
        second = importer.import_document(store, doc, store.path.parent, base)
        add(
            Step(
                "idempotent",
                second["versions_added"] == 0,
                "re-import wrote nothing"
                if second["versions_added"] == 0
                else f"re-import wrote {second['versions_added']} version(s): records change between identical imports",
            )
        )
        before = _snapshot(store.conn)
        store.rebuild()
        after = _snapshot(store.conn)
        differing = [t for t in TABLES if before[t] != after[t]]
        add(
            Step(
                "rebuild",
                not differing,
                "tables reproduced from the ledger"
                if not differing
                else f"differ after rebuild: {', '.join(differing)}",
            )
        )
        board_ids = [
            r[0] for r in store.conn.execute("SELECT id FROM boards WHERE deleted = 0")
        ]
        files = root / "export"
        exported = exporter.export(
            store.conn, board_ids, key="roundtrip", files_dir=files
        )
        export_errors = [
            str(p) for p in check_document(exported, files) if p.level == "error"
        ]
        copy = _store(root, "copy")
        if export_errors:
            add(Step("round trip", False, f"export is invalid: {export_errors[:3]}"))
        else:
            importer.import_document(copy, exported, copy.path.parent, files)
            kept = _content(copy.conn) == _content(store.conn)
            add(
                Step(
                    "round trip",
                    kept,
                    "export → import keeps every card, list and board"
                    if kept
                    else "cards, lists or boards differ after export → import",
                )
            )
        del first
        store.close()
        copy.close()
        if pages is not None:
            failures = pages(root / "first")
            add(
                Step(
                    "pages",
                    not failures,
                    "every kind of page renders"
                    if not failures
                    else "; ".join(failures[:5]),
                )
            )
    return result
