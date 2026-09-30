"""The board overview dates each board: created (from its Trello id) and last activity."""

from __future__ import annotations

from pathlib import Path

from treeeeeeeeeeeello.local import LocalLayer
from treeeeeeeeeeeello.store import Store
from treeeeeeeeeeeello.web import views


def test_created_comes_from_trello_ids_only(tmp_path: Path) -> None:
    store = Store(tmp_path / "store.sqlite3")
    LocalLayer(store.conn, actor="test")
    store.conn.execute(
        "INSERT INTO workspaces (id, name, display_name, raw) VALUES ('w1', 'one', 'One', '{}')"
    )
    store.conn.executemany(
        "INSERT INTO boards (id, workspace_id, name, closed, short_link, date_last_activity, raw)"
        " VALUES (?, 'w1', ?, 0, ?, ?, ?)",
        [
            # 0x5db38f26 = 2019-10-26T00:11:18Z
            ("5db38f260000000000000000", "Trello", "T", "2020-12-14T00:00:00Z", "{}"),
            ("acme:web", "Imported", "I", None, '{"$source": {"name": "Acme"}}'),
        ],
    )
    store.conn.commit()
    boards = {
        b["name"]: b for b in views.workspaces_with_boards(store.conn)[0]["boards"]
    }
    assert boards["Trello"]["created_at"] == "2019-10-26T00:11:18Z"
    assert boards["Imported"]["created_at"] is None
