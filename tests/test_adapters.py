"""Built-in adapters: each produces a valid, deterministic TIX document that imports
into the same tables as Trello (and re-imports without changes)."""

from __future__ import annotations

from pathlib import Path

import pytest

from treeeeeeeeeeeello.interchange import adapters, check, importer
from treeeeeeeeeeeello.interchange.adapters import AdapterError, iso_time, palette_color
from treeeeeeeeeeeello.local import LocalLayer
from treeeeeeeeeeeello.store import Store

FIXTURES = Path(__file__).parent / "fixtures" / "adapters"


def convert(name: str, path: Path, **options: str) -> dict:
    return adapters.get(name).convert(path, options)


def imported(tmp_path: Path, doc: dict, base: Path) -> Store:
    store = Store(tmp_path / "store.sqlite3")
    LocalLayer(store.conn, actor="test")
    importer.import_document(store, doc, store.path.parent, base)
    again = importer.import_document(store, doc, store.path.parent, base)
    assert again["versions_added"] == 0, (
        "re-importing the same conversion must change nothing"
    )
    return store


def rows(store: Store, sql: str) -> list[tuple]:
    return [tuple(r) for r in store.conn.execute(sql)]


@pytest.mark.parametrize(
    "name, fixture",
    [
        ("csv", "tasks.csv"),
        ("markdown", "notes"),
        ("github", "gh-issues.json"),
        ("github", "gh-rest.json"),
        ("trello-json", "trello-board.json"),
    ],
)
def test_valid_and_deterministic(name: str, fixture: str) -> None:
    path = FIXTURES / fixture
    doc = convert(name, path)
    assert [
        str(p)
        for p in check(doc, path if path.is_dir() else path.parent)
        if p.level == "error"
    ] == []
    assert convert(name, path) == doc


def test_csv(tmp_path: Path) -> None:
    doc = convert("csv", FIXTURES / "tasks.csv")
    assert doc["source"]["x"]["warnings"] == [
        "row 5: due 'someday' is not a date I can read; left out"
    ]
    store = imported(tmp_path, doc, FIXTURES)
    assert rows(store, "SELECT name FROM boards ORDER BY name") == [
        ("Mobile",),
        ("Website",),
    ]
    assert rows(
        store,
        "SELECT l.name, c.name, c.due, c.short_link FROM cards c JOIN lists l ON l.id = c.list_id"
        " WHERE c.short_link = 'T-1'",
    ) == [("To do", "Write the launch post", "2026-10-15", "T-1")]
    assert sorted(r[0] for r in rows(store, "SELECT name FROM labels")) == [
        "android",
        "bug",
        "bug",
        "launch",
        "writing",
    ]
    assert rows(
        store,
        "SELECT m.full_name FROM card_members cm JOIN members m ON m.id = cm.member_id JOIN cards c"
        " ON c.id = cm.card_id WHERE c.short_link = 'T-2'",
    ) == [("Bo Chen",)]
    assert rows(store, "SELECT due_complete FROM cards WHERE short_link = 'T-3'") == [
        (1,)
    ]


def test_csv_column_mapping_and_errors(tmp_path: Path) -> None:
    source = tmp_path / "odd.csv"
    source.write_text("Ticket;What;Where\n1;Do it;Backlog\n")
    doc = convert(
        "csv", source, **{"map.title": "What", "map.list": "Where", "map.id": "Ticket"}
    )
    assert doc["boards"][0]["cards"][0] == {
        "id": "odd/1",
        "name": "Do it",
        "list": "backlog",
        "ref": "1",
    }
    with pytest.raises(AdapterError, match="no such column"):
        convert("csv", source, **{"map.title": "Nope"})
    with pytest.raises(AdapterError, match="unknown option"):
        convert("csv", source, colour="red")


def test_markdown(tmp_path: Path) -> None:
    doc = convert("markdown", FIXTURES / "notes")
    store = imported(tmp_path, doc, FIXTURES / "notes")
    assert rows(store, "SELECT name FROM boards ORDER BY name") == [
        ("Home projects",),
        ("reading",),
    ]
    gate = store.conn.execute(
        "SELECT * FROM cards WHERE name = 'Fix the gate latch'"
    ).fetchone()
    assert gate["id"].endswith(
        ":home-home-projects-gate~" + gate["id"].rsplit("~", 1)[1]
    )  # the ^gate id is kept
    assert gate["description"] == "The spring is gone; the hardware store has them."
    assert rows(
        store,
        f"SELECT name, state FROM check_items WHERE card_id = '{gate['id']}' ORDER BY pos",
    ) == [("measure the latch", "complete"), ("buy a spring", "incomplete")]
    assert rows(
        store,
        "SELECT l.name FROM card_labels cl JOIN labels l ON l.id = cl.label_id JOIN cards c"
        " ON c.id = cl.card_id WHERE c.name = 'Book the chimney sweep' ORDER BY l.name",
    ) == [("done",), ("house",)]
    assert rows(
        store,
        "SELECT l.name FROM cards c JOIN lists l ON l.id = c.list_id WHERE c.name LIKE 'Finish%'",
    ) == [("Tasks",)]
    # Editing a card's text keeps its explicit id: an update, not a new card.
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "home.md").write_text(
        (FIXTURES / "notes" / "home.md")
        .read_text()
        .replace("gate latch", "garden gate latch")
    )
    (notes / "reading.md").write_text((FIXTURES / "notes" / "reading.md").read_text())
    result = importer.import_document(
        store,
        convert("markdown", notes, key=doc["source"]["key"]),
        store.path.parent,
        notes,
    )
    assert (
        result["diff"]["changed"] == {"card": 1}
        and not result["diff"]["added"]
        and not result["diff"]["removed"]
    )


def test_github_cli_json(tmp_path: Path) -> None:
    doc = convert("github", FIXTURES / "gh-issues.json")
    store = imported(tmp_path, doc, FIXTURES)
    assert rows(store, "SELECT name, url FROM boards") == [
        ("acme/web", "https://github.com/acme/web")
    ]
    assert rows(
        store,
        "SELECT c.short_link, l.name FROM cards c JOIN lists l ON l.id = c.list_id ORDER BY c.short_link",
    ) == [("web#12", "Open"), ("web#15", "Open"), ("web#9", "Closed")]
    assert rows(store, "SELECT text FROM comments") == [("Confirmed on Safari 19.",)]
    assert rows(store, "SELECT value_text FROM custom_field_items") == [("v2.1",)]
    assert {r[0]: r[1] for r in rows(store, "SELECT name, color FROM labels")}[
        "bug"
    ] == "red"


def test_github_label_lists_and_rest_shape(tmp_path: Path) -> None:
    doc = convert("github", FIXTURES / "gh-issues.json", lists="label:status:")
    assert [lst["name"] for lst in doc["boards"][0]["lists"]] == [
        "Closed",
        "Open",
        "in progress",
    ] or {lst["name"] for lst in doc["boards"][0]["lists"]} == {
        "Closed",
        "Open",
        "in progress",
    }
    rest = convert("github", FIXTURES / "gh-rest.json")
    cards = rest["boards"][0]["cards"]
    assert [c["ref"] for c in cards] == ["cli#3"]  # the pull request is skipped
    assert (
        cards[0]["x"] == {"comment_count": 2} and rest["boards"][0]["id"] == "acme/cli"
    )


def test_trello_export(tmp_path: Path) -> None:
    doc = convert("trello-json", FIXTURES / "trello-board.json")
    store = imported(tmp_path, doc, FIXTURES)
    card = store.conn.execute(
        "SELECT * FROM cards WHERE short_link = 'Card0001'"
    ).fetchone()
    assert card["created_at"].startswith(
        "2020-07-04"
    )  # from the Trello id, as for synced cards
    assert rows(store, "SELECT name, state FROM check_items ORDER BY pos") == [
        ("parse args", "complete"),
        ("save notes", "incomplete"),
    ]
    assert rows(store, "SELECT text FROM comments") == [("Started on the parser.",)]
    assert rows(store, "SELECT closed FROM cards WHERE short_link = 'Card0002'") == [
        (1,)
    ]
    assert rows(
        store, "SELECT type FROM actions WHERE type != 'commentCard' ORDER BY date"
    ) == [("createCard",), ("updateCard",)]


def test_helpers() -> None:
    assert [
        palette_color(c)
        for c in ("d73a4a", "0e8a16", "0075ca", "7057ff", "fbca04", "ededed")
    ] == ["red", "green", "blue", "purple", "yellow", "black"]
    assert [
        iso_time(v)
        for v in ("2026-10-01", "10/15/2026", "Oct 5, 2026", "15.10.2026", "soon", "")
    ] == ["2026-10-01", "2026-10-15", "2026-10-05", "2026-10-15", None, None]


def test_unknown_adapter_is_named() -> None:
    with pytest.raises(
        AdapterError, match="available: csv, github, markdown, trello-json"
    ):
        adapters.get("jira")
