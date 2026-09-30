"""Import a TIX document: document → namespaced ledger records → the same tables
Trello fills (docs/INTERCHANGE.md).

    records(doc)            pure: the ledger records the document stands for
    diff(store, plan)       what an import would add, change, leave, remove
    apply(store, plan, …)   write them as one run (versions only for real changes)

Idempotent: importing the same document again adds nothing. A `complete` board
has its missing lists/cards/labels/fields/checklists tombstoned (kept in the
ledger, gone from the views)."""

from __future__ import annotations

import hashlib
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..store import Store, content_hash, utcnow
from .project import EVENT_TYPES
from .validate import COLORS, require_valid

KIND_ORDER = (
    "workspace",
    "member",
    "board",
    "label",
    "custom_field",
    "list",
    "card",
    "checklist",
    "action",
)
TOMBSTONED = (
    "label",
    "custom_field",
    "list",
    "card",
    "checklist",
)  # never actions: history is kept


@dataclass
class Record:
    kind: str
    raw: dict[str, Any]
    board_id: str | None


@dataclass
class Plan:
    source: dict[str, Any]
    records: list[Record]
    complete_boards: set[str]  # namespaced ids of boards listed in full
    files: list[tuple[str, str, Path, str]] = field(
        default_factory=list
    )  # (attachment, card, file, stored path)
    warnings: list[str] = field(default_factory=list)


def _safe(part: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", part)[:80] or "_"


def slug(native: str) -> str:
    """A source id as it can appear in URLs and #fragments: [A-Za-z0-9._-], with a
    short hash of the original when anything had to change (so "a/b" and "a-b"
    stay distinct). Stable: the same source id always gives the same slug."""
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", native).strip("-")[:96] or "_"
    return s if s == native else f"{s}~{hashlib.sha1(native.encode()).hexdigest()[:6]}"


def records(doc: dict[str, Any], base_dir: Path | None = None) -> Plan:
    """The ledger records a (valid) document stands for, with ids namespaced by
    source.key so no two sources (or Trello) ever collide."""
    src = doc["source"]
    key = src["key"]
    source = {
        "key": key,
        "system": src["system"],
        "name": src.get("name") or src["system"],
        "url": src.get("url"),
    }

    def ns(
        value: Any,
    ) -> str | None:  # "acme/web#12" → "acme:acme-web-12~1f3a2b" (URL-safe, stable)
        return None if value is None else f"{key}:{slug(str(value))}"

    def base(kind_id: Any, **fields: Any) -> dict[str, Any]:
        return {"$tix": 1, "$source": source, "id": ns(kind_id), **fields}

    out: list[Record] = []
    plan = Plan(source=source, records=out, complete_boards=set())
    doc_complete = bool(doc.get("complete"))
    for w in doc.get("workspaces", []):
        out.append(
            Record(
                "workspace",
                base(w["id"], name=w["name"], url=w.get("url"), x=w.get("x")),
                None,
            )
        )
    for p in doc.get("people", []):
        out.append(
            Record(
                "member",
                base(p["id"], name=p.get("name"), handle=p.get("handle"), x=p.get("x")),
                None,
            )
        )
    for b in doc["boards"]:
        bid = ns(b["id"])
        if b.get("complete", doc_complete):
            plan.complete_boards.add(bid)
        out.append(
            Record(
                "board",
                base(
                    b["id"],
                    name=b["name"],
                    workspace=ns(b.get("workspace")),
                    description=b.get("description"),
                    url=b.get("url"),
                    closed=bool(b.get("closed")),
                    updated_at=b.get("updated_at"),
                    people=[ns(p) for p in b.get("people", [])],
                    x=b.get("x"),
                ),
                bid,
            )
        )
        for lab in b.get("labels", []):
            color = lab.get("color")
            if color and color.split("_")[0] not in COLORS:
                color = None
            out.append(
                Record(
                    "label",
                    base(
                        f"{b['id']}/label/{lab['id']}",
                        board=bid,
                        name=lab.get("name"),
                        color=color,
                        x=lab.get("x"),
                    ),
                    bid,
                )
            )
        label_id = {
            lab["id"]: ns(f"{b['id']}/label/{lab['id']}") for lab in b.get("labels", [])
        }
        field_id = {
            f["id"]: ns(f"{b['id']}/field/{f['id']}") for f in b.get("fields", [])
        }
        list_id = {
            lst["id"]: ns(f"{b['id']}/list/{lst['id']}") for lst in b.get("lists", [])
        }
        for f in b.get("fields", []):
            out.append(
                Record(
                    "custom_field",
                    {
                        "$tix": 1,
                        "$source": source,
                        "id": field_id[f["id"]],
                        "board": bid,
                        "name": f["name"],
                        "type": f["type"],
                        "x": f.get("x"),
                    },
                    bid,
                )
            )
        for i, lst in enumerate(b.get("lists", [])):
            out.append(
                Record(
                    "list",
                    {
                        "$tix": 1,
                        "$source": source,
                        "id": list_id[lst["id"]],
                        "board": bid,
                        "name": lst["name"],
                        "position": lst.get("position", float(i + 1) * 1024),
                        "closed": bool(lst.get("closed")),
                        "x": lst.get("x"),
                    },
                    bid,
                )
            )
        for i, c in enumerate(b.get("cards", [])):
            cid = ns(c["id"])
            attachments = []
            for att in c.get("attachments", []):
                aid = ns(f"{c['id']}/attachment/{att['id']}")
                stored = None
                if att.get("file") and base_dir is not None:
                    stored = str(
                        Path("attachments")
                        / _safe(cid)
                        / _safe(aid)
                        / _safe(att["name"])
                    )
                    plan.files.append((aid, cid, base_dir / att["file"], stored))
                attachments.append(
                    {
                        "id": aid,
                        "name": att["name"],
                        "url": att.get("url"),
                        "file": stored,
                        "mime_type": att.get("mime_type"),
                        "bytes": att.get("bytes"),
                        "at": att.get("at"),
                    }
                )
            out.append(
                Record(
                    "card",
                    base(
                        c["id"],
                        board=bid,
                        list=list_id.get(c.get("list")),
                        name=c["name"],
                        description=c.get("description"),
                        position=c.get("position", float(i + 1) * 1024),
                        closed=bool(c.get("closed")),
                        created_at=c.get("created_at"),
                        updated_at=c.get("updated_at"),
                        start=c.get("start"),
                        due=c.get("due"),
                        due_done=bool(c.get("due_done")),
                        url=c.get("url"),
                        ref=c.get("ref"),
                        labels=[label_id[x] for x in c.get("labels", [])],
                        people=[ns(x) for x in c.get("people", [])],
                        fields={
                            field_id[k]: v for k, v in (c.get("fields") or {}).items()
                        },
                        attachments=attachments,
                        x=c.get("x"),
                    ),
                    bid,
                )
            )
            for k, cl in enumerate(c.get("checklists", [])):
                clid = ns(f"{c['id']}/checklist/{cl['id']}")
                items = [
                    {
                        "id": ns(f"{c['id']}/checklist/{cl['id']}/item/{it['id']}"),
                        "name": it["name"],
                        "done": bool(it.get("done")),
                        "due": it.get("due"),
                        "person": ns(it.get("person")),
                        "position": it.get("position", float(n + 1) * 1024),
                    }
                    for n, it in enumerate(cl.get("items", []))
                ]
                out.append(
                    Record(
                        "checklist",
                        {
                            "$tix": 1,
                            "$source": source,
                            "id": clid,
                            "board": bid,
                            "card": cid,
                            "name": cl.get("name"),
                            "position": cl.get("position", float(k + 1)),
                            "items": items,
                            "x": cl.get("x"),
                        },
                        bid,
                    )
                )
            for cm in c.get("comments", []):
                out.append(
                    Record(
                        "action",
                        {
                            "$tix": 1,
                            "$source": source,
                            "id": ns(f"{c['id']}/comment/{cm['id']}"),
                            "event": "commented",
                            "type": "commentCard",
                            "date": cm.get("at") or "",
                            "board": bid,
                            "card": cid,
                            "list": list_id.get(c.get("list")),
                            "person": ns(cm.get("author")),
                            "text": cm["text"],
                            "data": {"text": cm["text"]},
                            "x": cm.get("x"),
                        },
                        bid,
                    )
                )
        card_ids = {c["id"] for c in b.get("cards", [])}
        for e in b.get("events", []):
            data: dict[str, Any] = {}
            if e["type"] == "moved":
                data = {
                    "listAfter": {"id": list_id.get(e.get("list"))},
                    "listBefore": {"id": list_id.get(e.get("from_list"))},
                }
            elif e["type"] in ("archived", "unarchived"):
                data = {"old": {"closed": e["type"] == "unarchived"}}
            elif e["type"] == "edited":
                data = {"old": {}}
            out.append(
                Record(
                    "action",
                    {
                        "$tix": 1,
                        "$source": source,
                        "id": ns(f"{b['id']}/event/{e['id']}"),
                        "event": e["type"],
                        "type": EVENT_TYPES[e["type"]],
                        "date": e["at"],
                        "board": bid,
                        "card": ns(e["card"]) if e.get("card") in card_ids else None,
                        "list": list_id.get(e.get("list")),
                        "person": ns(e.get("person")),
                        "text": e.get("text"),
                        "data": data,
                        "x": e.get("x"),
                    },
                    bid,
                )
            )
    return plan


@dataclass
class Diff:
    added: dict[str, int] = field(default_factory=dict)
    changed: dict[str, int] = field(default_factory=dict)
    unchanged: dict[str, int] = field(default_factory=dict)
    removed: dict[str, int] = field(default_factory=dict)
    examples: list[str] = field(default_factory=list)

    def bump(self, bucket: dict[str, int], kind: str) -> None:
        bucket[kind] = bucket.get(kind, 0) + 1

    def view(self) -> dict[str, Any]:
        return {
            "added": self.added,
            "changed": self.changed,
            "unchanged": self.unchanged,
            "removed": self.removed,
            "examples": self.examples[:20],
        }


def diff(store: Store, plan: Plan) -> Diff:
    """What applying the plan would do, without writing anything."""
    out = Diff()
    seen: dict[tuple[str, str], set[str]] = {}
    for rec in plan.records:
        head = store.conn.execute(
            "SELECT content_hash, deleted FROM object_heads WHERE kind = ? AND id = ?",
            (rec.kind, rec.raw["id"]),
        ).fetchone()
        if head is None:
            out.bump(out.added, rec.kind)
            if len(out.examples) < 20:
                out.examples.append(
                    f"+ {rec.kind} {rec.raw.get('name') or rec.raw['id']}"
                )
        elif head["content_hash"] != content_hash(rec.raw) or head["deleted"]:
            out.bump(out.changed, rec.kind)
            if len(out.examples) < 20:
                out.examples.append(
                    f"~ {rec.kind} {rec.raw.get('name') or rec.raw['id']}"
                )
        else:
            out.bump(out.unchanged, rec.kind)
        if rec.board_id in plan.complete_boards:
            seen.setdefault((rec.board_id, rec.kind), set()).add(rec.raw["id"])
    for board_id in plan.complete_boards:
        for kind in TOMBSTONED:
            ids = seen.get((board_id, kind), set())
            for row in store.conn.execute(
                "SELECT id FROM object_heads WHERE kind = ? AND board_id = ? AND deleted = 0",
                (kind, board_id),
            ):
                if row["id"] not in ids:
                    out.bump(out.removed, kind)
                    if len(out.examples) < 20:
                        out.examples.append(f"- {kind} {row['id']}")
    return out


@dataclass
class Report:
    run_id: int
    versions_added: int
    tombstones: int
    files_copied: int
    boards: list[str]


def apply(store: Store, plan: Plan, data_dir: Path) -> Report:
    """Write the plan as one import run: a version for each record that changed,
    tombstones for what a complete board no longer has, attachment files copied in."""
    key = plan.source["key"]
    run_id = store.start_run(
        f"import:{key}", "full" if plan.complete_boards else "incremental"
    )
    versions = tombstones = copied = 0
    boards = [r.raw["id"] for r in plan.records if r.kind == "board"]
    try:
        with store.transaction():
            seen: dict[tuple[str, str], set[str]] = {}
            for kind in KIND_ORDER:
                for rec in (r for r in plan.records if r.kind == kind):
                    if store.record(rec.kind, rec.raw, run_id, rec.board_id).changed:
                        versions += 1
                    if rec.board_id is not None:
                        seen.setdefault((rec.board_id, kind), set()).add(rec.raw["id"])
            for board_id in plan.complete_boards:
                for kind in TOMBSTONED:
                    tombstones += store.tombstone_missing(
                        board_id, kind, seen.get((board_id, kind), set()), run_id
                    )
            now = utcnow()
            for board_id in boards:
                store.conn.execute(
                    "INSERT INTO sync_state (board_id, workspace, last_fetched_at, last_full_sync_at)"
                    " VALUES (?, ?, ?, ?) ON CONFLICT(board_id) DO UPDATE SET workspace = excluded.workspace,"
                    " last_fetched_at = excluded.last_fetched_at,"
                    " last_full_sync_at = coalesce(excluded.last_full_sync_at, sync_state.last_full_sync_at)",
                    (
                        board_id,
                        f"import:{key}",
                        now,
                        now if board_id in plan.complete_boards else None,
                    ),
                )
        for attachment_id, card_id, source_file, stored in plan.files:
            payload = source_file.read_bytes()
            digest = hashlib.sha256(payload).hexdigest()
            existing = store.attachment_file(attachment_id)
            if existing is not None and existing["sha256"] == digest:
                continue
            target = data_dir / stored
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source_file, target)
            store.record_attachment_file(
                attachment_id, card_id, stored, len(payload), digest, run_id
            )
            copied += 1
    except Exception as exc:
        store.finish_run(run_id, "failed", f"{type(exc).__name__}: {exc}")
        raise
    store.finish_run(
        run_id,
        "ok",
        boards_seen=len(boards),
        boards_fetched=len(boards),
        versions_added=versions,
        tombstones=tombstones,
        actions_added=sum(1 for r in plan.records if r.kind == "action"),
    )
    return Report(run_id, versions, tombstones, copied, boards)


def import_document(
    store: Store,
    doc: dict[str, Any],
    data_dir: Path,
    base_dir: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Validate, plan, and either report the diff (dry run) or apply it."""
    warnings = require_valid(doc, base_dir)
    plan = records(doc, base_dir)
    adapter_warnings = [
        f"adapter: {w}" for w in (doc["source"].get("x") or {}).get("warnings", [])
    ]
    result: dict[str, Any] = {
        "source": plan.source,
        "boards": len([r for r in plan.records if r.kind == "board"]),
        "diff": diff(store, plan).view(),
        "warnings": [str(w) for w in warnings] + adapter_warnings,
    }
    if not dry_run:
        report = apply(store, plan, data_dir)
        result |= {
            "run": report.run_id,
            "versions_added": report.versions_added,
            "tombstones": report.tombstones,
            "files_copied": report.files_copied,
        }
    return result
