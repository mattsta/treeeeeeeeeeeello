"""A made-up world to try everything on: Tranquility Commons, a small colony on the Moon.

`world.json` holds the people, labels, boards and storylines; `cards/<list>.json` the
cards of each list; `files/` what is attached to them. Dates are stored as days ago, so
the colony is always busy *now*. `build()` turns it into a store: an earlier state first,
then today's, so there is history to look at, then boards made by rules, pins, and local
edits. Everything goes through the same importer and edit layer as real data.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .. import chat
from ..config import AppConfig
from ..interchange import importer
from ..local import LocalLayer
from ..plugins import synthetic
from ..store import Store

HERE = Path(__file__).parent
CARD_KEYS = {
    *("key", "name", "desc", "labels", "people", "created", "active", "due"),
    *(
        "due_done",
        "archived",
        "fields",
        "checklists",
        "comments",
        "from",
        "attachments",
    ),
}
LINK = re.compile(r"\{\{([\w-]+)\}\}")
BOARDS = {
    "Storm watch": """\
description = "Everything the coming solar storm touches, wherever it lives"

[[select]]
plugin = "text"
any = ["storm", "shelter", "radio blackout"]

[score]
plugin = "priority.v1"

[layout]
group_by = "list"
""",
    "First things first": """\
description = "Every open card, ranked by due date, recent life and unfinished checklists"

[score]
plugin = "priority.v1"

[layout]
group_by = "score_band"
limit = 60
""",
}
CATEGORIES = """\
description = "This week's work, sorted by a local chat model into our own categories"

[source]
boards = ["Tranquility Commons"]

[[select]]
plugin = "stale"
days = 21
negate = true

[classify]
plugin = "llm.categorize"
categories = { "Staying alive" = "air, water, power, pressure, health, safety drills", "Growing and eating" = "plants, greenhouse, kitchen, food", "Building and fixing" = "construction, rovers, machines, repairs", "Knowing things" = "science, telescope, software, school", "Being together" = "festival, visitors, crew life, the cat", "Getting stuff" = "supplies, cargo, budget, orders from Earth" }

[layout]
group_by = "category"
"""


class DemoError(ValueError):
    pass


def world() -> dict[str, Any]:
    return json.loads((HERE / "world.json").read_text())


def lists(w: dict[str, Any]) -> Iterator[tuple[str, str, str, int]]:
    """(board key, list key, list name, how many cards it holds)."""
    for board, b in w["boards"].items():
        for key, (name, count) in b["lists"].items():
            yield board, key, name, count


def load_cards(w: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """{list key: its cards}, for the lists that have a file."""
    return {
        key: json.loads(file.read_text())
        for _, key, _, _ in lists(w)
        if (file := HERE / "cards" / f"{key}.json").exists()
    }


def problems() -> list[str]:
    """Everything wrong with the world's files, in words."""
    w = world()
    cards = load_cards(w)
    found: list[str] = []
    home = {key: board for board, key, _, _ in lists(w)}
    keys: dict[str, str] = {}
    for key, rows in cards.items():
        for c in rows:
            if c.get("key") in keys:
                found.append(f"{key}: {c['key']} is also in {keys[c['key']]}")
            keys[c.get("key", "")] = key
    for anchor, key in w["anchors"].items():
        if key in cards and keys.get(anchor) != key:
            found.append(f"{key}: the anchor card {anchor} is missing")
    for _, key, _, count in lists(w):
        if key not in cards:
            found.append(f"{key}: no file yet")
        elif len(cards[key]) != count:
            found.append(f"{key}: {len(cards[key])} cards, not {count}")
    complete = len(cards) == len(home)
    for key, rows in cards.items():
        old = home[key] == "landing"
        for c in rows:
            at = f"{key}/{c.get('key')}"

            def bad(text: str, where: str = at) -> None:
                found.append(f"{where}: {text}")

            if unknown := set(c) - CARD_KEYS:
                bad(f"unknown fields {sorted(unknown)}")
            if missing := {"key", "name", "created", "active"} - set(c):
                bad(f"missing {sorted(missing)}")
                continue
            if c["key"] not in w["anchors"] and not c["key"].startswith(f"{key}-"):
                bad(f"its key should start with {key}-")
            if not 0 <= c["active"] <= c["created"] <= (700 if old else 400):
                bad(f"created {c['created']} and active {c['active']} days ago")
            for kind, names in (("labels", w["labels"]), ("people", w["people"])):
                if unknown := set(c.get(kind, [])) - set(names):
                    bad(f"unknown {kind} {sorted(unknown)}")
            if unknown := set(c.get("fields", {})) - set(w["fields"]):
                bad(f"unknown custom fields {sorted(unknown)}")
            if c.get("fields", {}).get("Sector", "North") not in w["sectors"]:
                bad(f"unknown sector {c['fields']['Sector']}")
            if "from" in c and home.get(c["from"]) != home[key]:
                bad(f"came from {c['from']}, which is not a list on its board")
            for comment in c.get("comments", []):
                if comment["by"] not in w["people"]:
                    bad(f"a comment by {comment['by']}, who is nobody")
                if not c["active"] <= comment["at"] <= c["created"]:
                    bad(f"a comment {comment['at']} days ago, outside its life")
            for name in c.get("attachments", []):
                if not (HERE / "files" / name).exists():
                    bad(f"no file {name}")
            for target in LINK.findall(json.dumps(c)):
                if target not in keys and (complete or target not in w["anchors"]):
                    bad(f"links to {target}, which does not exist")
    return found


# --- the document ----------------------------------------------------------------


def _shift(key: str, hours: int = 11) -> timedelta:
    """A steady little offset per card, so not everything happens on the hour."""
    n = int(hashlib.sha256(key.encode()).hexdigest()[:8], 16)
    return timedelta(minutes=n % (hours * 60))


FRESH = 7  # cards active in the last week look different in the earlier state


@dataclass
class _Teller:
    """Turns the stored cards into TIX: dates, links between cards, and events."""

    now: datetime
    before: bool
    refs: dict[str, tuple[str, str]]  # card key → (its ref, its name)

    def text(self, value: str) -> str:
        return LINK.sub(lambda m: "[{1}](/r/{0})".format(*self.refs[m[1]]), value)

    def ago(self, days: float, key: str) -> str:
        at = self.now - timedelta(days=days) - _shift(key)
        return at.strftime("%Y-%m-%dT%H:%M:%SZ")

    def card(
        self, c: dict[str, Any], list_key: str, position: int
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """(the card, what happened to it)."""
        key, created, active = c["key"], c["created"], c["active"]
        fresh = self.before and active <= FRESH
        came_from, middle = c.get("from"), (created + active) / 2
        people = c.get("people") or ["ingrid"]
        events: list[dict[str, Any]] = []

        def event(kind: str, days: float, n: int = 0, **more: Any) -> None:
            events.append(
                {
                    "id": f"{key}-{kind}-{n}",
                    "type": kind,
                    "at": self.ago(days, f"{key}{kind}{n}"),
                    "card": key,
                    "person": people[n % len(people)],
                    **more,
                }
            )

        event("created", created, list=came_from or list_key)
        if came_from and not fresh:
            event("moved", middle, from_list=came_from, list=list_key)
        checklists = []
        for j, checklist in enumerate(c.get("checklists", [])):
            ticked = [i for i, x in enumerate(checklist["items"]) if x[:4] == "[x] "]
            if fresh:
                ticked = ticked[:-1]  # the last one was ticked since
            items = []
            for k, item in enumerate(checklist["items"]):
                name = self.text(item.removeprefix("[x] "))
                items.append(
                    {"id": f"{key}-{j}-{k}", "name": name, "done": k in ticked}
                )
                if k in ticked:
                    event("checked", active + (middle - active) / (k + 1), 10 * j + k)
            checklists.append(
                {"id": f"{key}-{j}", "name": checklist["name"], "items": items}
            )
        archived = bool(c.get("archived")) and not fresh
        if archived:
            event("archived", active)
        due = c.get("due")
        updated = min(active + FRESH + 1, created) if fresh else active
        return {
            "id": key,
            "ref": self.refs[key][0],
            "list": came_from if fresh and came_from else list_key,
            "name": c["name"],
            "description": self.text(c.get("desc", "")) or None,
            "position": position,
            "closed": archived,
            "created_at": self.ago(created, key),
            "updated_at": self.ago(updated, key),
            "due": None
            if due is None
            else (self.now + timedelta(days=due)).strftime("%Y-%m-%dT17:00:00Z"),
            "due_done": bool(c.get("due_done")) and not fresh,
            "labels": c.get("labels", []),
            "people": c.get("people", []),
            "fields": c.get("fields", {}),
            "checklists": checklists,
            "comments": [
                {
                    "id": f"{key}-c{n}",
                    "author": comment["by"],
                    "at": self.ago(comment["at"], f"{key}{n}"),
                    "text": self.text(comment["text"]),
                }
                for n, comment in enumerate(c.get("comments", []))
                if not (fresh and comment["at"] <= FRESH)
            ],
            "attachments": [
                {
                    "id": f"{key}-{name}",
                    "name": name,
                    "file": f"files/{name}",
                    "at": self.ago(active, name),
                }
                for name in c.get("attachments", [])
            ],
        }, events


def document(now: datetime, before: bool = False) -> dict[str, Any]:
    """The whole world as one TIX document. `before`: as it was a little earlier, with
    moved cards still in the list they came from and this week's work not yet done."""
    w = world()
    cards = load_cards(w)
    prefix = {"colony": "TC", "liaison": "EL", "landing": "FL"}
    refs: dict[str, tuple[str, str]] = {}
    for board, key, _, _ in lists(w):
        for c in cards.get(key, []):
            refs[c["key"]] = (f"{prefix[board]}-{101 + len(refs)}", c["name"])
    teller = _Teller(now, before, refs)
    boards = []
    for board, b in w["boards"].items():
        rows, events = [], []
        for list_key in b["lists"]:
            for i, c in enumerate(cards.get(list_key, []), 1):
                row, happened = teller.card(c, list_key, i)
                rows.append(row)
                events += happened
        boards.append(
            {
                "id": board,
                "workspace": b["workspace"],
                "name": b["name"],
                "description": b["description"],
                "closed": b.get("closed", False),
                "updated_at": max((r["updated_at"] for r in rows), default=None),
                "people": list(w["people"]),
                "labels": [
                    {"id": n, "name": n, "color": color}
                    for n, color in w["labels"].items()
                ],
                "fields": [
                    {"id": n, "name": n, "type": kind}
                    for n, kind in w["fields"].items()
                ],
                "lists": [
                    {"id": key, "name": name, "position": n}
                    for n, (key, (name, _)) in enumerate(b["lists"].items(), 1)
                ],
                "cards": rows,
                "events": events,
            }
        )
    return {
        "format": "tix/1",
        "source": w["source"],
        "complete": True,
        "people": [{"id": k, "name": n, "handle": k} for k, n in w["people"].items()],
        "workspaces": [{"id": k, "name": n} for k, n in w["workspaces"].items()],
        "boards": boards,
    }


# --- the store --------------------------------------------------------------------


def build(
    config: AppConfig,
    now: datetime | None = None,
    env_file: Path = Path(".env"),
    progress: Callable[..., None] = lambda *_: None,
) -> dict[str, Any]:
    """Make the colony's store in `config.data_dir`, which must not hold one yet."""
    if config.db_path.exists():
        raise DemoError(f"there is a store in {config.data_dir} already")
    if found := problems():
        raise DemoError("; ".join(found[:5]))
    now = now or datetime.now(UTC)
    chat_model = chat.from_config(config, env_file)
    with Store(config.db_path) as store:
        with store.sync_lock():
            for before in (True, False):
                progress("the colony a few days ago" if before else "the colony today")
                result = importer.import_document(
                    store, document(now, before), config.data_dir, HERE
                )
        LocalLayer(store.conn)
        synthetic.seed_starters(store.conn)
        for name, toml in BOARDS.items():
            synthetic.define(store.conn, name, toml)
            progress(f"the board {name!r}, made by rules")
            synthetic.build(store.conn, name)
        if chat_model:  # built when it is opened: it asks the model
            synthetic.define(store.conn, "Sorted by a model", CATEGORIES)
        _edit(store)
        count = store.conn.execute("SELECT count(*) FROM cards").fetchone()[0]
    return {
        "cards": count,
        "boards": result["boards"],
        "data_dir": str(config.data_dir),
    }


def _edit(store: Store) -> None:
    """What people did here, on top of what the source says."""
    conn = store.conn

    def card(key: str) -> str:
        return f"moon:{key}"

    mina = LocalLayer(conn, actor="web:Mina", init_schema=False)
    bo = LocalLayer(conn, actor="web:Bo", init_schema=False)
    mina.update(
        "card",
        card("algae-tank3"),
        name="Tank 3 is green, but less green than yesterday",
    )
    mina.add_note(
        card("algae-tank3"), "UV lamp borrowed from the clinic. Give it back by Friday."
    )
    bo.update("card", card("biscuit-trip"), closed=1)
    bo.add_note(card("biscuit-wheel"), "New bearing fits. Test drive tomorrow, slowly.")
    build = synthetic.latest_build(conn, "Storm watch")
    placed = synthetic.placements(conn, build["id"]) if build else []
    columns = {p["list_name"] for p in placed}
    wanted = "Tranquility Commons › Today"
    for key in ("storm-movie", "storm-covers"):
        if wanted in columns:
            synthetic.pin(conn, "Storm watch", card(key), wanted, "web:Mina")
