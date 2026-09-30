"""TIX: validate, import (idempotent, complete boards tombstone), rebuild, export, round trips."""

from __future__ import annotations

import copy
import json
import re
import sqlite3
from pathlib import Path

import pytest

from treeeeeeeeeeeello import report
from treeeeeeeeeeeello.interchange import check, exporter, importer, load
from treeeeeeeeeeeello.interchange.validate import InvalidDocument
from treeeeeeeeeeeello.local import LocalLayer
from treeeeeeeeeeeello.store import Store

from .test_report import seed

EXAMPLE = Path(__file__).parent.parent / "docs" / "examples" / "acme.tix.json"
URL_SAFE = re.compile(r"^[\w:.~-]+$")


def SLUG(native: str, key: str = "acme") -> str:
    return f"{key}:{importer.slug(native)}"


def fresh(tmp_path: Path, name: str = "store") -> Store:
    store = Store(tmp_path / name / "store.sqlite3")
    LocalLayer(store.conn, actor="test")
    return store


def do_import(store: Store, doc: dict, tmp_path: Path, dry_run: bool = False) -> dict:
    return importer.import_document(
        store, doc, data_dir=store.path.parent, base_dir=EXAMPLE.parent, dry_run=dry_run
    )


def table(conn: sqlite3.Connection, sql: str) -> list[tuple]:
    return [tuple(r) for r in conn.execute(sql)]


def test_the_example_is_valid() -> None:
    assert check(load(EXAMPLE), EXAMPLE.parent) == []


@pytest.mark.parametrize(
    "change, pointer, message",
    [
        (lambda d: d.update(format="tix/9"), "/format", "tix/1"),
        (
            lambda d: d["boards"][0]["cards"][0].update(list="nowhere"),
            "/boards/0/cards/0/list",
            "no list 'nowhere'",
        ),
        (
            lambda d: d["boards"][0]["cards"][1].update(id="acme/web#12"),
            "/boards/0/cards/1/id",
            "duplicate card id",
        ),
        (
            lambda d: d["boards"][0]["cards"][0].update(labels=["nope"]),
            "/boards/0/cards/0/labels/0",
            "no label",
        ),
        (
            lambda d: d["boards"][0]["cards"][0]["comments"][0].update(author="ghost"),
            "/boards/0/cards/0/comments/0/author",
            "no person 'ghost'",
        ),
        (
            lambda d: d["boards"][0]["events"][1].update(from_list="limbo"),
            "/boards/0/events/1/from_list",
            "no list",
        ),
        (
            lambda d: d["boards"][0]["cards"][0]["attachments"][0].update(
                file="files/missing.pdf"
            ),
            "/boards/0/cards/0/attachments/0/file",
            "file not found",
        ),
        (
            lambda d: d["source"].update(key="Has Spaces"),
            "/source/key",
            "does not match",
        ),
    ],
)
def test_problems_point_at_the_value(change, pointer: str, message: str) -> None:
    doc = load(EXAMPLE)
    change(doc)
    problems = check(doc, EXAMPLE.parent)
    assert any(p.pointer == pointer and message in p.message for p in problems), [
        str(p) for p in problems
    ]


def test_import_fills_the_same_tables_as_trello(tmp_path: Path) -> None:
    store = fresh(tmp_path)
    result = do_import(store, load(EXAMPLE), tmp_path)
    conn = store.conn
    assert result["diff"]["added"]["card"] == 3 and result["files_copied"] == 1
    board_id = SLUG("acme/web")
    assert table(conn, "SELECT id, name, workspace_id FROM boards") == [
        (board_id, "acme/web", "acme:acme")
    ]
    assert table(conn, "SELECT name FROM lists ORDER BY pos") == [
        ("Triage",),
        ("Doing",),
        ("Done",),
    ]
    card = conn.execute("SELECT * FROM cards WHERE short_link = 'web#12'").fetchone()
    assert card["id"] == SLUG("acme/web#12") and card["list_id"] == SLUG(
        "acme/web/list/doing"
    )
    for kind_table in (
        "boards",
        "lists",
        "cards",
        "labels",
        "check_items",
        "checklists",
        "attachments",
        "actions",
    ):
        for (object_id,) in table(conn, f"SELECT id FROM {kind_table}"):
            assert URL_SAFE.match(object_id), (
                f"{kind_table}: {object_id!r} is not URL-safe"
            )
    assert card["created_at"] == "2026-09-01T10:00:00Z"
    assert table(
        conn,
        "SELECT l.name FROM card_labels cl JOIN labels l ON l.id = cl.label_id "
        f"WHERE cl.card_id = '{card['id']}'",
    ) == [("bug",)]
    assert table(
        conn,
        "SELECT m.username FROM card_members cm JOIN members m ON m.id = cm.member_id "
        f"WHERE cm.card_id = '{card['id']}'",
    ) == [("octocat",)]
    assert table(conn, "SELECT name, state FROM check_items ORDER BY pos") == [
        ("Reproduce", "complete"),
        ("Fix the cookie flags", "incomplete"),
    ]
    assert table(conn, "SELECT text FROM comments") == [("Confirmed on Safari 19.",)]
    assert table(conn, "SELECT value_text FROM custom_field_items") == [("3",)]
    stored = conn.execute("SELECT local_path FROM attachment_files").fetchone()[0]
    assert (store.path.parent / stored).read_text().startswith("Acme web: login spec")
    assert conn.execute("SELECT workspace, mode, status FROM sync_runs").fetchone()[
        :
    ] == ("import:acme", "full", "ok")
    # Reports read imported activity like Trello's: one move, two creations in 2026-09.
    sc = report.scope(conn, board=board_id)
    sept = next(
        p
        for p in report.build(conn, sc)["activity"]["periods"]
        if p["period"] == "2026-09"
    )
    assert (
        sept["kinds"]["moved"] == 1
        and sept["kinds"]["created"] == 2
        and sept["kinds"]["commented"] == 1
    )


def test_reimport_is_idempotent_and_complete_boards_remove_what_disappeared(
    tmp_path: Path,
) -> None:
    store = fresh(tmp_path)
    doc = load(EXAMPLE)
    do_import(store, doc, tmp_path)
    again = do_import(store, doc, tmp_path)
    assert (
        again["versions_added"] == 0
        and again["tombstones"] == 0
        and again["files_copied"] == 0
    )
    assert not again["diff"]["added"] and not again["diff"]["changed"]

    changed = copy.deepcopy(doc)
    changed["boards"][0]["cards"][0]["name"] = "Login fails on Safari and iOS"
    del changed["boards"][0]["cards"][2]  # web#9 is gone from the source
    preview = do_import(store, changed, tmp_path, dry_run=True)
    assert preview["diff"]["changed"] == {"card": 1} and preview["diff"]["removed"] == {
        "card": 1
    }
    assert "run" not in preview  # a dry run writes nothing
    result = do_import(store, changed, tmp_path)
    assert result["versions_added"] == 1 and result["tombstones"] == 1
    assert table(
        store.conn, "SELECT short_link FROM eff_cards ORDER BY short_link"
    ) == [("web#12",), ("web#15",)]
    versions = table(
        store.conn,
        f"SELECT deleted FROM object_versions WHERE id = '{SLUG('acme/web#9')}' ORDER BY seq",
    )
    assert versions == [
        (0,),
        (1,),
    ]  # the removed card is kept in the ledger, with a tombstone


def test_partial_feeds_only_add_and_update(tmp_path: Path) -> None:
    store = fresh(tmp_path)
    do_import(store, load(EXAMPLE), tmp_path)
    partial = load(EXAMPLE)
    partial["complete"] = False
    partial["boards"][0]["cards"] = partial["boards"][0]["cards"][:1]
    partial["boards"][0]["events"] = [
        e for e in partial["boards"][0]["events"] if e["card"] == "acme/web#12"
    ]
    assert do_import(store, partial, tmp_path)["tombstones"] == 0
    assert store.conn.execute("SELECT count(*) FROM eff_cards").fetchone()[0] == 3


def test_rebuild_reproduces_imported_state(tmp_path: Path) -> None:
    store = fresh(tmp_path)
    do_import(store, load(EXAMPLE), tmp_path)
    before = {
        t: table(store.conn, f"SELECT * FROM {t} ORDER BY 1")
        for t in (
            "boards",
            "lists",
            "cards",
            "labels",
            "check_items",
            "actions",
            "attachments",
        )
    }
    store.rebuild()
    after = {t: table(store.conn, f"SELECT * FROM {t} ORDER BY 1") for t in before}
    assert after == before


def test_local_edits_work_on_imported_cards_and_are_exported(tmp_path: Path) -> None:
    store = fresh(tmp_path)
    do_import(store, load(EXAMPLE), tmp_path)
    LocalLayer(store.conn, actor="test").update(
        "card", SLUG("acme/web#15"), name="Dark mode is too faint"
    )
    doc = exporter.export(store.conn, [SLUG("acme/web")])
    assert "Dark mode is too faint" in {c["name"] for c in doc["boards"][0]["cards"]}
    mirror = exporter.export(store.conn, [SLUG("acme/web")], local_edits=False)
    assert "Dark mode colours are too faint" in {
        c["name"] for c in mirror["boards"][0]["cards"]
    }


def test_export_import_round_trip(tmp_path: Path) -> None:
    """Any board (here: Trello-shaped rows) → TIX → a fresh store: same content."""
    source = fresh(tmp_path, "trello")
    seed(source.conn)
    files = tmp_path / "export"
    doc = exporter.export(source.conn, ["b1", "b2"], key="copy", files_dir=files)
    assert check(doc, files) == [], [str(p) for p in check(doc, files)]
    json.dumps(doc)  # serialisable as is
    target = fresh(tmp_path, "copy")
    importer.import_document(target, doc, data_dir=target.path.parent, base_dir=files)

    def summary(conn: sqlite3.Connection, boards: tuple[str, ...]) -> dict:
        marks = ", ".join("?" for _ in boards)
        return {
            "boards": sorted(
                r[0]
                for r in conn.execute(
                    f"SELECT name FROM boards WHERE id IN ({marks})", boards
                )
            ),
            "lists": sorted(
                r[0]
                for r in conn.execute(
                    f"SELECT name FROM lists WHERE board_id IN ({marks})", boards
                )
            ),
            "cards": sorted(
                (r[0], r[1], r[2], r[3])
                for r in conn.execute(
                    f"SELECT c.name, l.name, c.closed, c.due FROM eff_cards c LEFT JOIN lists l ON l.id = c.list_id"
                    f" WHERE c.board_id IN ({marks})",
                    boards,
                )
            ),
            "items": sorted(
                tuple(r) for r in conn.execute("SELECT name, state FROM check_items")
            ),
        }

    assert summary(target.conn, ("copy:b1", "copy:b2")) == summary(
        source.conn, ("b1", "b2")
    )


def test_invalid_documents_are_refused_whole(tmp_path: Path) -> None:
    store = fresh(tmp_path)
    doc = load(EXAMPLE)
    doc["boards"][0]["cards"][0]["list"] = "nowhere"
    with pytest.raises(InvalidDocument):
        do_import(store, doc, tmp_path)
    assert store.conn.execute("SELECT count(*) FROM cards").fetchone()[0] == 0
    assert store.conn.execute("SELECT count(*) FROM sync_runs").fetchone()[0] == 0
