"""Workspace sync: pull Trello state into the local ledger, incrementally.

Trello has no "give me everything changed since T" endpoint for cards, so
incremental sync combines two cheap signals:

* `board.dateLastActivity`: one request lists every board in the workspace
  with this timestamp. Boards whose timestamp matches the last sync are
  skipped entirely (0 further requests).
* `GET /boards/{id}/actions?since=<last action id>`: the board's event log
  (comments, moves, edits). Only new events are fetched.

A board that did change is re-snapshotted with 2 requests (board + nested
resources, then all cards) no matter how many cards it has. Content hashing
then writes new versions only for objects that actually changed, so storage
grows with the size of the change, not the size of the board.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from .client import TrelloClient, TrelloError
from .config import AppConfig, WorkspaceConfig
from .store import BOARD_SCOPED_KINDS, Store, utcnow

NESTED_BOARD_KEYS = (
    "lists",
    "labels",
    "members",
    "customFields",
    "checklists",
    "cards",
    "actions",
)

Progress = Callable[[str], None]


@dataclass
class SyncReport:
    run_id: int
    mode: str
    boards_seen: int = 0
    boards_fetched: int = 0
    boards_skipped: list[str] = field(default_factory=list)
    versions_added: int = 0
    tombstones: int = 0
    actions_added: int = 0
    attachments_downloaded: int = 0
    attachments_failed: int = 0
    requests: int = 0
    rate_wait_s: float = 0.0


def board_matches(board: dict[str, Any], selectors: tuple[str, ...]) -> bool:
    if not selectors:
        return True
    return any(
        s in (board["id"], board.get("shortLink"), board.get("name")) for s in selectors
    )


def safe_filename(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._")
    return cleaned[:120] or "file"


class WorkspaceSync:
    def __init__(
        self,
        client: TrelloClient,
        store: Store,
        config: AppConfig,
        workspace: WorkspaceConfig,
        progress: Progress = lambda _msg: None,
    ):
        self.client = client
        self.store = store
        self.config = config
        self.workspace = workspace
        self.progress = progress

    def run(
        self,
        full: bool = False,
        board_selectors: tuple[str, ...] = (),
        download_attachments: bool | None = None,
    ) -> SyncReport:
        """Sync this workspace. Raises SyncBusy if another sync holds the store."""
        with self.store.sync_lock():
            return self._run(full, board_selectors, download_attachments)

    def _run(
        self,
        full: bool,
        board_selectors: tuple[str, ...],
        download_attachments: bool | None,
    ) -> SyncReport:
        mode = "full" if full else "incremental"
        run_id = self.store.start_run(self.workspace.name, mode)
        report = SyncReport(run_id=run_id, mode=mode)
        self.client.observer = lambda call: self.store.log_call(run_id, call)
        requests_before = self.client.request_count
        wait_before = self.client.limiter.total_waited_s
        download = (
            self.workspace.download_attachments
            if download_attachments is None
            else download_attachments
        )
        selectors = board_selectors or self.workspace.boards

        try:
            workspace_id, boards = self._listing(run_id, report)
            changed = self._board_states(
                workspace_id, boards, run_id, report, look_up=not selectors
            )
            for board in boards:
                if not board_matches(board, selectors):
                    continue
                if board.get("closed") and not self.workspace.include_closed_boards:
                    continue
                report.boards_seen += 1
                state = self.store.sync_state(board["id"])
                unchanged = (
                    state is not None
                    and board["id"] not in changed
                    and state["date_last_activity"] == board.get("dateLastActivity")
                )
                if unchanged and not full:
                    report.boards_skipped.append(board["name"])
                    self.progress(f"· {board['name']}: unchanged since last sync")
                else:
                    try:
                        self._sync_board(
                            board["id"],
                            run_id,
                            report,
                            full=full,
                            last_action_id=(
                                None
                                if full or state is None
                                else state["last_action_id"]
                            ),
                        )
                    except TrelloError as exc:
                        # A board someone else owns may be listed but closed to us.
                        if not self.workspace.outside or exc.status not in (
                            401,
                            403,
                            404,
                        ):
                            raise
                        self.progress(f"! {board['name']}: can't be read ({exc})")
                        continue
                # Every board, changed or not: files missing locally (never fetched,
                # or a previous download failed/was interrupted) are fetched now.
                if download:
                    self._download_attachments(board["id"], run_id, report)
        except BaseException as exc:
            self._finish(
                report, requests_before, wait_before, status="failed", error=repr(exc)
            )
            raise
        self._finish(report, requests_before, wait_before, status="ok")
        return report

    def _listing(
        self, run_id: int, report: SyncReport
    ) -> tuple[str | None, list[dict[str, Any]]]:
        """(workspace id, its boards). Closed boards too (still one request): that is
        how a board we already have is noticed when it is closed."""
        if self.workspace.outside:
            mine = {org["id"] for org in self.client.my_organizations()}
            boards = self.client.my_boards()
            return None, [b for b in boards if b.get("idOrganization") not in mine]
        org = self.client.organization(self.workspace.organization)
        with self.store.transaction():
            report.versions_added += self.store.record(
                "workspace", org, run_id, None
            ).changed
        return org["id"], self.client.organization_boards(
            self.workspace.organization, include_closed=True
        )

    def _board_states(
        self,
        workspace_id: str | None,
        listed: list[dict[str, Any]],
        run_id: int,
        report: SyncReport,
        look_up: bool,
    ) -> set[str]:
        """Bring what we know about each mirrored board's own state up to date: closed,
        reopened, moved to another workspace, or deleted. None of these need change its
        last activity. Returns the ids of boards that must be fetched for it."""
        found = {b["id"]: b for b in listed}
        fetch: set[str] = set()
        known = self.store.conn.execute(
            "SELECT b.id, b.name, b.closed, b.deleted, b.workspace_id, s.workspace, v.raw"
            " FROM boards b JOIN sync_state s ON s.board_id = b.id"
            " JOIN object_heads h ON h.kind = 'board' AND h.id = b.id"
            " JOIN object_versions v ON v.seq = h.seq"
        ).fetchall()
        for board in known:
            ours = (
                board["workspace_id"] == workspace_id
                if workspace_id
                else board["workspace"] == self.workspace.name
            )
            if not ours and board["id"] not in found:
                continue
            now, deleted, what = found.get(board["id"]), False, ""
            if now is None:
                if board["deleted"] or not look_up:
                    continue
                try:
                    now = self.client.board_state(board["id"])
                    what = "moved to another workspace"
                except TrelloError as exc:
                    if exc.status != 404:
                        self.progress(f"! {board['name']}: can't be checked ({exc})")
                        continue
                    now, deleted, what = {}, True, "no longer on Trello"
            closed = bool(now.get("closed", board["closed"]))
            if closed != bool(board["closed"]):
                what = "closed on Trello" if closed else "reopened on Trello"
            elif board["deleted"]:
                what = "back on Trello"
            elif not what:
                continue
            if not closed or self.workspace.include_closed_boards:
                fetch.add(board["id"])
            with self.store.transaction():
                raw = {**json.loads(board["raw"]), **now}
                recorded = self.store.record(
                    "board", raw, run_id, board["id"], deleted=deleted
                )
            if recorded.changed:
                report.versions_added += 1
                report.tombstones += deleted
                self.progress(f"✓ {board['name']}: {what}")
        return fetch

    def _finish(
        self,
        report: SyncReport,
        requests_before: int,
        wait_before: float,
        status: str,
        error: str | None = None,
    ) -> None:
        report.requests = self.client.request_count - requests_before
        report.rate_wait_s = round(self.client.limiter.total_waited_s - wait_before, 2)
        self.store.finish_run(
            report.run_id,
            status,
            error,
            requests=report.requests,
            boards_seen=report.boards_seen,
            boards_fetched=report.boards_fetched,
            versions_added=report.versions_added,
            tombstones=report.tombstones,
            actions_added=report.actions_added,
            rate_wait_s=report.rate_wait_s,
        )

    def _sync_board(
        self,
        board_id: str,
        run_id: int,
        report: SyncReport,
        full: bool,
        last_action_id: str | None,
    ) -> None:
        snapshot = self.client.board_snapshot(board_id)
        cards = self.client.board_cards(board_id)
        name = snapshot.get("name", board_id)
        added = 0

        with self.store.transaction():
            board_raw = {
                k: v for k, v in snapshot.items() if k not in NESTED_BOARD_KEYS
            }
            added += self.store.record("board", board_raw, run_id, board_id).changed
            for member in snapshot.get("members") or []:
                added += self.store.record("member", member, run_id, None).changed

            seen: dict[str, list[str]] = {kind: [] for kind in BOARD_SCOPED_KINDS}
            nested = (
                ("label", snapshot.get("labels")),
                ("custom_field", snapshot.get("customFields")),
                ("list", snapshot.get("lists")),
                ("card", cards),
                ("checklist", snapshot.get("checklists")),
            )
            for kind, items in nested:
                for item in items or []:
                    seen[kind].append(item["id"])
                    added += self.store.record(kind, item, run_id, board_id).changed

            tombstones = sum(
                self.store.tombstone_missing(board_id, kind, ids, run_id)
                for kind, ids in seen.items()
            )

            newest_action_id = last_action_id
            new_actions = 0
            for index, action in enumerate(
                self.client.board_actions(board_id, since=last_action_id)
            ):
                if index == 0:
                    newest_action_id = action["id"]
                new_actions += self.store.record(
                    "action", action, run_id, board_id
                ).changed

            now = utcnow()
            fields: dict[str, str | None] = {
                "date_last_activity": snapshot.get("dateLastActivity"),
                "last_action_id": newest_action_id,
                "last_fetched_at": now,
            }
            if full or last_action_id is None:
                fields["last_full_sync_at"] = now
            self.store.save_sync_state(board_id, self.workspace.name, **fields)

        report.boards_fetched += 1
        report.versions_added += added + new_actions
        report.tombstones += tombstones
        report.actions_added += new_actions
        self.progress(
            f"✓ {name}: {len(cards)} cards, {added} changed objects, "
            f"{tombstones} deleted, {new_actions} new actions"
        )

    def _download_attachments(
        self, board_id: str, run_id: int, report: SyncReport
    ) -> None:
        rows = self.store.conn.execute(
            "SELECT a.id, a.card_id, a.name, a.url FROM attachments a JOIN cards c ON c.id = a.card_id"
            " WHERE c.board_id = ? AND a.is_upload = 1",
            (board_id,),
        ).fetchall()
        for row in rows:
            if self.store.attachment_file(row["id"]):
                continue
            relative = (
                Path("attachments")
                / row["card_id"]
                / row["id"]
                / safe_filename(row["name"] or "file")
            )
            destination = self.config.data_dir / relative
            try:
                size = self.client.download(row["url"], destination)
            except (httpx.HTTPError, OSError) as exc:
                # Recorded and retried next sync; one bad file doesn't abort the import.
                self.store.record_attachment_error(
                    row["id"], row["card_id"], f"{type(exc).__name__}: {exc}", run_id
                )
                report.attachments_failed += 1
                self.progress(f"  ✗ {row['name']}: {exc}")
                continue
            digest = hashlib.sha256(destination.read_bytes()).hexdigest()
            self.store.record_attachment_file(
                row["id"], row["card_id"], str(relative), size, digest, run_id
            )
            report.attachments_downloaded += 1
            self.progress(f"  ↓ {relative} ({size} bytes)")
