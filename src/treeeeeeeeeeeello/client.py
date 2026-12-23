"""Read-only Trello REST client.

Only GET requests exist here on purpose: nothing in treeeeeeeeeeeello can
modify Trello. Credentials travel in the `Authorization` header (never the
URL), so request logs are safe to keep.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self
from urllib.parse import urlsplit

import httpx

from .config import Credentials
from .ratelimit import RateLimiter

API_BASE = "https://api.trello.com/1"
AUTHORIZE_URL = "https://trello.com/1/authorize"
RETRY_STATUSES = {429, 500, 502, 503, 504}
ACTIONS_PAGE_LIMIT = 1000

# What one "board snapshot" request pulls in, as nested resources.
BOARD_SNAPSHOT_PARAMS = {
    "fields": "all",
    "lists": "all",
    "list_fields": "all",
    "labels": "all",
    "label_fields": "all",
    "labels_limit": "1000",
    "members": "all",
    "member_fields": "all",
    "memberships": "all",
    "customFields": "true",
    "checklists": "all",
    "checklist_fields": "all",
}

CARD_PARAMS = {
    "fields": "all",
    "attachments": "true",
    "attachment_fields": "all",
    "customFieldItems": "true",
    "checkItemStates": "true",
    "stickers": "true",
    "pluginData": "true",
}


class TrelloError(Exception):
    def __init__(self, status: int, path: str, body: str):
        super().__init__(f"Trello {status} on {path}: {body[:200]}")
        self.status = status
        self.path = path


@dataclass(frozen=True)
class CallRecord:
    """One HTTP exchange, handed to the observer for logging."""

    method: str
    path: str
    params: dict[str, str]
    status: int
    duration_ms: float
    response_bytes: int
    attempt: int
    rate_limit: dict[str, int | None]


def authorize_url(
    api_key: str, app_name: str = "treeeeeeeeeeeello", expiration: str = "never"
) -> str:
    """URL where a user grants a read-only token for this API key."""
    request = httpx.Request(
        "GET",
        AUTHORIZE_URL,
        params={
            "key": api_key,
            "name": app_name,
            "scope": "read",
            "expiration": expiration,
            "response_type": "token",
        },
    )
    return str(request.url)


class TrelloClient:
    def __init__(
        self,
        credentials: Credentials,
        limiter: RateLimiter | None = None,
        observer: Callable[[CallRecord], None] | None = None,
        transport: httpx.BaseTransport | None = None,
        max_attempts: int = 6,
        timeout_s: float = 60.0,
    ):
        self.limiter = limiter or RateLimiter()
        self.observer = observer
        self.max_attempts = max_attempts
        self.request_count = 0
        self._auth_header = f'OAuth oauth_consumer_key="{credentials.key}", oauth_token="{credentials.token}"'
        self._http = httpx.Client(
            base_url=API_BASE,
            headers={"Authorization": self._auth_header, "Accept": "application/json"},
            timeout=timeout_s,
            transport=transport,
            follow_redirects=True,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _send(self, path: str, params: dict[str, str] | None) -> httpx.Response:
        params = params or {}
        for attempt in range(1, self.max_attempts + 1):
            self.limiter.acquire()
            started = time.perf_counter()
            response = self._http.get(path, params=params)
            self.request_count += 1
            self.limiter.observe(response.headers)
            self._record(
                path,
                params,
                response.status_code,
                started,
                len(response.content),
                attempt,
            )
            if response.status_code in RETRY_STATUSES and attempt < self.max_attempts:
                self.limiter.backoff(attempt, response.headers.get("retry-after"))
                continue
            if response.status_code >= 400:
                raise TrelloError(response.status_code, path, response.text)
            return response
        raise AssertionError("unreachable")

    def _record(
        self,
        path: str,
        params: dict[str, str],
        status: int,
        started: float,
        size: int,
        attempt: int,
    ) -> None:
        if not self.observer:
            return
        token_bucket = self.limiter.buckets.get("api-token")
        key_bucket = self.limiter.buckets.get("api-key")
        self.observer(
            CallRecord(
                method="GET",
                path=path,
                params=params,
                status=status,
                duration_ms=(time.perf_counter() - started) * 1000,
                response_bytes=size,
                attempt=attempt,
                rate_limit={
                    "token_remaining": token_bucket.remaining if token_bucket else None,
                    "key_remaining": key_bucket.remaining if key_bucket else None,
                },
            )
        )

    def get(self, path: str, **params: str) -> Any:
        return self._send(path, params).json()

    # --- typed entry points -------------------------------------------------

    def me(self) -> dict[str, Any]:
        return self.get("/members/me", fields="id,username,fullName,idOrganizations")

    def my_organizations(self) -> list[dict[str, Any]]:
        return self.get("/members/me/organizations", fields="all")

    def my_boards(self) -> list[dict[str, Any]]:
        """Every board this token can see, closed ones and other people's included."""
        return self.get(
            "/members/me/boards",
            filter="all",
            fields="id,name,closed,dateLastActivity,shortLink,url,idOrganization",
        )

    def organization(self, org: str) -> dict[str, Any]:
        return self.get(f"/organizations/{org}", fields="all")

    def organization_boards(
        self, org: str, include_closed: bool
    ) -> list[dict[str, Any]]:
        return self.get(
            f"/organizations/{org}/boards",
            filter="all" if include_closed else "open",
            fields="id,name,closed,dateLastActivity,shortLink,url",
        )

    def board_state(self, board_id: str) -> dict[str, Any]:
        """One board's own fields only. TrelloError 404: it was deleted, or this
        token can no longer see it."""
        return self.get(
            f"/boards/{board_id}",
            fields="id,name,closed,dateLastActivity,shortLink,url,idOrganization",
        )

    def board_snapshot(self, board_id: str) -> dict[str, Any]:
        """Board + lists + labels + members + custom fields + checklists in one call."""
        return self.get(f"/boards/{board_id}", **BOARD_SNAPSHOT_PARAMS)

    def board_cards(self, board_id: str) -> list[dict[str, Any]]:
        """Every card (open and archived) with attachments and custom field values."""
        return self.get(f"/boards/{board_id}/cards/all", **CARD_PARAMS)

    def board_actions(
        self, board_id: str, since: str | None = None
    ) -> Iterator[dict[str, Any]]:
        """All actions newer than `since` (an action id or ISO date), newest first.

        Trello pages actions by walking `before` backwards from the newest.
        """
        before: str | None = None
        while True:
            params = {
                "filter": "all",
                "limit": str(ACTIONS_PAGE_LIMIT),
                "fields": "all",
                "memberCreator": "true",
                "memberCreator_fields": "id,username,fullName",
                "reactions": "true",
            }
            if since:
                params["since"] = since
            if before:
                params["before"] = before
            page = self.get(f"/boards/{board_id}/actions", **params)
            yield from page
            if len(page) < ACTIONS_PAGE_LIMIT:
                return
            before = page[-1]["id"]

    def download(self, url: str, destination: Path) -> int:
        """Stream an attachment to disk, rate-limited, retried, and logged like
        every API call. Writes to `<name>.part` and renames on success, so an
        interrupted download never leaves a truncated file in place."""
        host = urlsplit(url).hostname or ""
        is_trello = host == "trello.com" or host.endswith(".trello.com")
        headers = (
            {"Authorization": self._auth_header} if is_trello else {}
        )  # never sent to other hosts
        log_path = urlsplit(url).path if is_trello else url
        destination.parent.mkdir(parents=True, exist_ok=True)
        partial = destination.with_name(destination.name + ".part")
        for attempt in range(1, self.max_attempts + 1):
            self.limiter.acquire()
            started = time.perf_counter()
            total = 0
            with httpx.stream(
                "GET", url, headers=headers, follow_redirects=True, timeout=120
            ) as response:
                self.request_count += 1
                self.limiter.observe(response.headers)
                if response.status_code < 400:
                    with partial.open("wb") as fh:
                        for chunk in response.iter_bytes():
                            fh.write(chunk)
                            total += len(chunk)
            self._record(log_path, {}, response.status_code, started, total, attempt)
            if response.status_code in RETRY_STATUSES and attempt < self.max_attempts:
                self.limiter.backoff(attempt, response.headers.get("retry-after"))
                continue
            response.raise_for_status()
            partial.replace(destination)
            return total
        raise AssertionError("unreachable")
