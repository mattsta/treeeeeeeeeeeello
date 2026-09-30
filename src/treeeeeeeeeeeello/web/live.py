"""Live boards: one in-process hub fans out committed ops and short-lived signals
(presence, leases, drags, cursors) to every page on the same view. Protocol and
rules: docs/LIVE.md.

Threading: the hub's state is touched from the event loop (WebSocket handlers,
tailer, ticker, reaper) and read from route threads (lease checks, poke), with
no GIL, so it is guarded by one lock and every send goes through the loop
(`call_soon_threadsafe`). Committed changes are never taken from clients: the
tailer reads new `local_ops` rows (written by routes or the CLI) and describes
them via a callback that renders each changed tile once.

Cost at scale (measured with `treeeeeeeeeeeello loadtest`): every message is
JSON-encoded once, however many pages receive it; cursors and presence are
collected per room and sent as one batched message per room per tick, so their
cost grows with the number of rooms and active people, not people squared.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
import threading
import time
from collections import Counter, deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from starlette.websockets import WebSocket, WebSocketDisconnect

from ..store import connect

log = logging.getLogger("treeeeeeeeeeeello.live")

LEASE_TTL_S = 15.0  # a lease lives this long after its last renewal
PEER_TIMEOUT_S = (
    45.0  # a connection silent for this long is dropped (clients ping every 15 s)
)
QUEUE_MAX = 512
REPLAY_MAX = 1000
TAIL_POLL_S = 1.0  # also catches writers in other processes (CLI)
TICK_S = 0.1  # cursors and presence changes go out batched, once per room per tick
MAX_CURSORS = 30  # per room and tick: the most recently moved ones

# Presence colours: distinct in light and dark mode, assigned from the user id.
COLOURS = (
    "#2a78d6",
    "#eb6834",
    "#1baf7a",
    "#a35bd6",
    "#d6a019",
    "#d64a7a",
    "#3aa8b8",
    "#7a8a1f",
)

VOLATILE = {
    "cursors",
    "drag",
    "peers_delta",
}  # dropped first when a client falls behind

Message = dict[str, Any]
Frame = tuple[str, str]  # (message type, encoded JSON): encoded once, queued for many
# describe(conn, op_row) → [(rooms, message)] for one op-log row (None: nothing to show)
Describe = Callable[[sqlite3.Connection, sqlite3.Row], list[tuple[list[str], Message]]]


def encode(message: Message) -> Frame:
    return message["type"], json.dumps(message, separators=(",", ":"))


class Locked(Exception):
    """An edit touches something another client holds a lease on."""

    def __init__(self, key: str, holder: Client):
        self.key, self.holder = key, holder
        field_name = key.rsplit(":", 1)[-1]
        what = {
            "name": "the title",
            "description": "the description",
            "position": "this card's position",
        }
        super().__init__(
            f"{holder.name} is editing {what.get(field_name, field_name)} right now; "
            "try again when they finish"
        )


def colour_for(user: str) -> str:
    return COLOURS[int(hashlib.sha1(user.encode()).hexdigest(), 16) % len(COLOURS)]


@dataclass(eq=False)
class Client:
    id: str
    user: str
    name: str
    colour: str
    queue: asyncio.Queue
    rooms: set[str] = field(default_factory=set)
    card: str | None = None  # the card this page has open
    seen: float = field(default_factory=time.monotonic)

    def public(self, leases: dict[str, Lease]) -> Message:
        return {
            "client": self.id,
            "user": self.user,
            "name": self.name,
            "colour": self.colour,
            "card": self.card,
            "editing": sorted(
                k for k, lease in leases.items() if lease.client == self.id
            ),
        }

    def who(self) -> Message:
        return {
            "client": self.id,
            "user": self.user,
            "name": self.name,
            "colour": self.colour,
        }


@dataclass
class Lease:
    key: str
    client: str
    expires: float


class Hub:
    def __init__(
        self,
        db_path: Path,
        describe: Describe,
        tick_s: float = TICK_S,
        lease_ttl_s: float = LEASE_TTL_S,
    ):
        self.db_path = db_path
        self.describe = describe
        self.tick_s, self.lease_ttl_s = tick_s, lease_ttl_s
        self.lock = threading.Lock()
        self.clients: dict[str, Client] = {}
        self.rooms: dict[str, set[Client]] = {}
        self.leases: dict[str, Lease] = {}
        self.drags: dict[
            str, tuple[str, str]
        ] = {}  # client → (card, room) of an in-progress drag
        self.replay: deque[tuple[int, list[str], Frame]] = deque(maxlen=REPLAY_MAX)
        # Batched per room until the next tick:
        self.cursor_moves: dict[
            str, dict[str, Message]
        ] = {}  # room → client → {by, x, y}
        self.presence_set: dict[
            str, set[str]
        ] = {}  # room → clients whose presence changed
        self.presence_gone: dict[str, set[str]] = {}  # room → clients that left
        self.seq = 0
        self.loop: asyncio.AbstractEventLoop | None = None
        self.wake: asyncio.Event | None = None
        self.tasks: list[asyncio.Task] = []
        self.counters: Counter[str] = Counter()  # event-loop thread only; shown on /ops

    # --- lifecycle ---------------------------------------------------------------

    async def start(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.wake = asyncio.Event()
        self.seq = await asyncio.to_thread(self._max_seq)
        self.tasks = [
            asyncio.create_task(self._tail(), name="live-tail"),
            asyncio.create_task(self._tick(), name="live-tick"),
            asyncio.create_task(self._reap(), name="live-reap"),
        ]
        log.info("live hub started at op #%d", self.seq)

    async def stop(self) -> None:
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks = []

    def notify_all(self, message: Message) -> None:
        """Send one message to every connected page (any thread)."""

        def send() -> None:
            self._send(self._everyone(), encode(message))

        if self.loop is not None:
            self.loop.call_soon_threadsafe(send)

    def notify_room(self, room: str, message: Message) -> None:
        """Send one message to every page in a room (any thread)."""
        if self.loop is not None:
            self.loop.call_soon_threadsafe(
                lambda: self._send(self._members(room), encode(message))
            )

    def poke(self) -> None:
        """Something was written to the op log: broadcast it now (any thread)."""
        if self.loop is not None and self.wake is not None:
            self.loop.call_soon_threadsafe(self.wake.set)

    # --- sending (event-loop thread) ------------------------------------------------

    def _put(self, client: Client, frame: Frame) -> None:
        """Queue one encoded message. A client too slow to keep up loses volatile
        messages first; if ops would be lost, its queue is replaced by one resync."""
        try:
            client.queue.put_nowait(frame)
            self.counters["frames_queued"] += 1
            depth = client.queue.qsize()
            self.counters["max_queue_depth"] = max(
                self.counters["max_queue_depth"], depth
            )
        except asyncio.QueueFull:
            if frame[0] in VOLATILE:
                self.counters["dropped_volatile"] += 1
                return
            while not client.queue.empty():
                client.queue.get_nowait()
            self.counters["resyncs_forced"] += 1
            client.queue.put_nowait(
                encode({"type": "resync", "why": "you fell behind"})
            )

    def _send(
        self, clients: Iterable[Client], frame: Frame, exclude: str | None = None
    ) -> None:
        for c in clients:
            if c.id != exclude:
                self._put(c, frame)

    def _members(self, *rooms: str) -> set[Client]:
        with self.lock:
            return (
                set().union(*(self.rooms.get(r, set()) for r in rooms))
                if rooms
                else set()
            )

    def _everyone(self) -> list[Client]:
        with self.lock:
            return list(self.clients.values())

    def broadcast(
        self, room: str, message: Message, exclude: str | None = None
    ) -> None:
        self._send(self._members(room), encode(message), exclude)

    def _presence_changed(
        self, client: Client, rooms: Iterable[str] | None = None
    ) -> None:
        with self.lock:
            for room in rooms if rooms is not None else client.rooms:
                self.presence_set.setdefault(room, set()).add(client.id)

    # --- leases (checked from route threads) ------------------------------------------

    def holder(self, key: str) -> Client | None:
        with self.lock:
            lease = self.leases.get(key)
            if lease is None or lease.expires < time.monotonic():
                return None
            return self.clients.get(lease.client)

    def check(self, keys: list[str], client: str | None) -> None:
        """Raise Locked if another client holds a live lease on any of `keys`."""
        for key in keys:
            holder = self.holder(key)
            if holder is not None and holder.id != client:
                raise Locked(key, holder)

    def _lease(self, client: Client, key: str, op: str) -> None:
        now = time.monotonic()
        changed = False
        with self.lock:
            current = self.leases.get(key)
            held_by = (
                current.client
                if current is not None
                and current.expires >= now
                and current.client in self.clients
                else None
            )
            denied: Message | None = None
            if op in ("acquire", "renew"):
                if held_by is not None and held_by != client.id:
                    denied = {
                        "type": "denied",
                        "key": key,
                        "holder": self.clients[held_by].who(),
                    }
                else:
                    changed = held_by is None
                    self.leases[key] = Lease(key, client.id, now + self.lease_ttl_s)
            elif held_by == client.id:  # release
                del self.leases[key]
                changed = True
        if denied:
            self._put(client, encode(denied))
            return
        if changed:
            self._announce_lease(key, client)

    def _announce_lease(self, key: str, touched: Client | None) -> None:
        """Leases change rarely: every page hears about them (encoded once) and
        ignores cards it does not show. Only the holder's presence changes."""
        holder = self.holder(key)
        self._send(
            self._everyone(),
            encode(
                {
                    "type": "lease",
                    "key": key,
                    "holder": holder.who() if holder else None,
                }
            ),
        )
        if touched is not None:
            self._presence_changed(touched)

    # --- connections -------------------------------------------------------------------

    async def serve(self, ws: WebSocket) -> None:
        await ws.accept()
        try:
            hello = json.loads(await asyncio.wait_for(ws.receive_text(), 10))
        except TimeoutError, WebSocketDisconnect, ValueError:
            await ws.close(code=4400)
            return
        if hello.get("type") != "hello" or not hello.get("client"):
            await ws.close(code=4400, reason="expected hello")
            return
        user = str(hello.get("user") or hello["client"])[:64]
        client = Client(
            id=str(hello["client"])[:64],
            user=user,
            name=str(hello.get("name") or "someone")[:40],
            colour=self._colour(user),
            queue=asyncio.Queue(QUEUE_MAX),
        )
        with self.lock:
            old = self.clients.get(client.id)
            self.clients[client.id] = client
        if old is not None:  # same page reconnecting over a half-dead socket
            self._drop(old, replaced=True)
            old.queue.put_nowait(("close", ""))
        sender = asyncio.create_task(self._pump(ws, client))
        try:
            self._put(
                client,
                encode(
                    {
                        "type": "welcome",
                        "client": client.id,
                        "colour": client.colour,
                        "seq": self.seq,
                    }
                ),
            )
            rooms = {str(r) for r in hello.get("rooms") or []}
            last = hello.get("last_seq")
            self._join(
                client, rooms, replay_from=int(last) if isinstance(last, int) else None
            )
            while True:
                message = json.loads(await ws.receive_text())
                client.seen = time.monotonic()
                self._handle(client, message)
        except WebSocketDisconnect:
            pass
        except Exception:
            log.exception("live connection %s (%s) failed", client.id, client.name)
        finally:
            sender.cancel()
            self._drop(client)

    def _colour(self, user: str) -> str:
        """A person's colour: the same in every tab, and different from everyone else
        present while the palette lasts (their hashed colour when it is free)."""
        with self.lock:
            for c in self.clients.values():
                if c.user == user:
                    return c.colour
            taken = {c.colour for c in self.clients.values()}
        start = COLOURS.index(colour_for(user))
        for i in range(len(COLOURS)):
            if (colour := COLOURS[(start + i) % len(COLOURS)]) not in taken:
                return colour
        return COLOURS[start]

    async def _pump(self, ws: WebSocket, client: Client) -> None:
        try:
            while True:
                kind, text = await client.queue.get()
                if kind == "close":
                    await ws.close(code=4000, reason="replaced by a newer connection")
                    return
                await ws.send_text(text)
                self.counters["frames_sent"] += 1
                self.counters["bytes_sent"] += len(text)
        except WebSocketDisconnect, RuntimeError:
            pass

    def _join(
        self, client: Client, rooms: set[str], replay_from: int | None = None
    ) -> None:
        now = time.monotonic()
        with self.lock:
            client.rooms |= rooms
            for room in rooms:
                self.rooms.setdefault(room, set()).add(client)
                self.presence_gone.get(room, set()).discard(client.id)
            peers = {
                room: [c.public(self.leases) for c in self.rooms[room]]
                for room in rooms
            }
            leases = [
                (k, self.clients.get(lease.client))
                for k, lease in self.leases.items()
                if lease.expires >= now
            ]
            drags = [
                (self.clients.get(cid), card, room)
                for cid, (card, room) in self.drags.items()
                if room in rooms
            ]
        for (
            room,
            members,
        ) in (
            peers.items()
        ):  # the joiner gets everyone at once; the others a delta next tick
            self._put(client, encode({"type": "peers", "room": room, "peers": members}))
        self._presence_changed(client, rooms)
        if replay_from is not None:
            self._replay(client, rooms, replay_from)
        for key, holder in leases:  # current leases, so fields show who holds them
            if holder is not None and holder.id != client.id:
                self._put(
                    client,
                    encode({"type": "lease", "key": key, "holder": holder.who()}),
                )
        for other, card, room in drags:
            if other is not None and other.id != client.id:
                self._put(
                    client,
                    encode(
                        {
                            "type": "drag",
                            "by": other.who(),
                            "card": card,
                            "phase": "start",
                            "room": room,
                        }
                    ),
                )

    def _replay(self, client: Client, rooms: set[str], after: int) -> None:
        if after >= self.seq:
            return
        oldest = self.replay[0][0] if self.replay else self.seq + 1
        if after < oldest - 1:
            self._put(
                client,
                encode({"type": "resync", "why": "missed too many changes while away"}),
            )
            return
        for seq, op_rooms, frame in list(self.replay):
            if seq > after and rooms & set(op_rooms):
                self._put(client, frame)

    def _leave(self, client: Client, rooms: set[str]) -> None:
        with self.lock:
            client.rooms -= rooms
            for room in rooms:
                self.rooms.get(room, set()).discard(client)
                self.presence_gone.setdefault(room, set()).add(client.id)
                self.presence_set.get(room, set()).discard(client.id)
                self.cursor_moves.setdefault(room, {})[client.id] = {
                    "by": client.who(),
                    "x": None,
                    "y": None,
                }

    def _drop(self, client: Client, replaced: bool = False) -> None:
        with self.lock:
            if not replaced and self.clients.get(client.id) is not client:
                return  # replaced by a newer connection of the same page: already dropped
            if not replaced:
                del self.clients[client.id]
            released = [
                k for k, lease in self.leases.items() if lease.client == client.id
            ]
            for key in released:
                del self.leases[key]
            drag = self.drags.pop(client.id, None)
        if drag:
            self.broadcast(
                drag[1],
                {
                    "type": "drag",
                    "by": client.who(),
                    "card": drag[0],
                    "phase": "end",
                    "room": drag[1],
                },
            )
        self._leave(client, set(client.rooms))
        for key in released:
            self._announce_lease(key, None)
        log.info(
            "live: %s (%s) left; released %d lease(s)",
            client.name,
            client.id,
            len(released),
        )

    def _handle(self, client: Client, m: Message) -> None:
        kind = m.get("type")
        if kind == "ping":
            self._put(client, ("pong", '{"type":"pong"}'))
        elif kind == "join":
            self._join(client, {str(m["room"])}, replay_from=m.get("last_seq"))
        elif kind == "leave":
            self._leave(client, {str(m["room"])})
        elif kind == "view":
            client.card = str(m["card"]) if m.get("card") else None
            self._presence_changed(client)
        elif kind == "lease":
            key = str(m.get("key", ""))
            if key.startswith("card:") and m.get("op") in (
                "acquire",
                "renew",
                "release",
            ):
                self._lease(client, key, m["op"])
        elif kind == "drag":
            self._drag(client, m)
        elif kind == "cursor":
            room = str(m.get("room", ""))
            if room in client.rooms:
                with self.lock:
                    moves = self.cursor_moves.setdefault(room, {})
                    moves.pop(client.id, None)  # re-insert: most recent last
                    moves[client.id] = {
                        "by": client.who(),
                        "x": m.get("x"),
                        "y": m.get("y"),
                    }
        elif kind == "rename":
            client.name = str(m.get("name") or client.name)[:40]
            self._presence_changed(client)

    def _drag(self, client: Client, m: Message) -> None:
        card, room, phase = (
            str(m.get("card", "")),
            str(m.get("room", "")),
            m.get("phase"),
        )
        if room not in client.rooms or phase not in ("start", "over", "end"):
            return
        key = f"card:{card}:position"
        if phase == "start":
            holder = self.holder(key)
            if holder is not None and holder.id != client.id:
                self._put(
                    client,
                    encode({"type": "denied", "key": key, "holder": holder.who()}),
                )
                return
            with self.lock:
                self.drags[client.id] = (card, room)
            self._lease(client, key, "acquire")
        elif phase == "over":  # a drag in progress keeps its lease alive
            with self.lock:
                lease = self.leases.get(key)
                if lease is not None and lease.client == client.id:
                    lease.expires = time.monotonic() + self.lease_ttl_s
        else:
            with self.lock:
                self.drags.pop(client.id, None)
            self._lease(client, key, "release")
        self.broadcast(
            room,
            {
                "type": "drag",
                "by": client.who(),
                "card": card,
                "phase": phase,
                "list": m.get("list"),
                "index": m.get("index"),
                "room": room,
            },
            exclude=client.id,
        )

    # --- background: op tailer, batching ticker, reaper ------------------------------------

    def _max_seq(self) -> int:
        conn = connect(self.db_path, read_only=True)
        try:
            return conn.execute(
                "SELECT coalesce(max(id), 0) FROM local_ops"
            ).fetchone()[0]
        except sqlite3.OperationalError:
            return 0
        finally:
            conn.close()

    def _read_new(self, after: int) -> list[tuple[int, list[str], Frame | None]]:
        conn = connect(self.db_path, read_only=True)
        try:
            out: list[tuple[int, list[str], Frame | None]] = []
            for row in conn.execute(
                "SELECT * FROM local_ops WHERE id > ? ORDER BY id LIMIT 500", (after,)
            ):
                try:
                    described = self.describe(conn, row)
                except Exception:
                    log.exception(
                        "live: could not describe op #%d; clients will resync",
                        row["id"],
                    )
                    described = [
                        (
                            [f"board:{row['board_id']}"],
                            {"type": "resync", "why": f"op #{row['id']}"},
                        )
                    ]
                for rooms, message in described:
                    out.append(
                        (row["id"], rooms, encode({**message, "seq": row["id"]}))
                    )
                if not described:
                    out.append((row["id"], [], None))
            return out
        finally:
            conn.close()

    async def _tail(self) -> None:
        assert self.wake is not None
        while True:
            try:
                await asyncio.wait_for(self.wake.wait(), TAIL_POLL_S)
            except TimeoutError:
                pass
            self.wake.clear()
            try:
                new = await asyncio.to_thread(self._read_new, self.seq)
            except Exception:
                log.exception("live: reading the op log failed; retrying")
                await asyncio.sleep(TAIL_POLL_S)
                continue
            for seq, rooms, frame in new:
                self.seq = max(self.seq, seq)
                if frame is None:
                    continue
                self.replay.append((seq, rooms, frame))
                self._send(
                    self._members(*rooms), frame
                )  # once per page, even if it is in several rooms
                self.counters["ops_broadcast"] += 1

    def _flush(self) -> None:
        """Send what collected since the last tick: per room, one message with the
        cursor moves and one with the presence changes."""
        with self.lock:
            moves, self.cursor_moves = self.cursor_moves, {}
            changed, self.presence_set = self.presence_set, {}
            gone, self.presence_gone = self.presence_gone, {}
            deltas = {}
            for room in set(changed) | set(gone):
                peers = [
                    self.clients[c].public(self.leases)
                    for c in changed.get(room, ())
                    if c in self.clients and room in self.clients[c].rooms
                ]
                deltas[room] = {
                    "type": "peers_delta",
                    "room": room,
                    "set": peers,
                    "gone": sorted(gone.get(room, ())),
                }
        for room, delta in deltas.items():
            if delta["set"] or delta["gone"]:
                self._send(self._members(room), encode(delta))
        for room, by_client in moves.items():
            recent = list(by_client.values())[-MAX_CURSORS:]
            self._send(
                self._members(room),
                encode({"type": "cursors", "room": room, "moves": recent}),
            )

    async def _tick(self) -> None:
        while True:
            await asyncio.sleep(self.tick_s)
            try:
                self._flush()
            except Exception:
                log.exception("live: batching tick failed; continuing")

    async def _reap(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            now = time.monotonic()
            with self.lock:
                expired = [
                    (k, self.clients.get(lease.client))
                    for k, lease in self.leases.items()
                    if lease.expires < now
                ]
                for key, _ in expired:
                    del self.leases[key]
                silent = [
                    c for c in self.clients.values() if now - c.seen > PEER_TIMEOUT_S
                ]
            for key, holder in expired:
                self._announce_lease(key, holder)
            for client in silent:
                log.info("live: %s (%s) went silent; dropping", client.name, client.id)
                self._put(client, ("close", ""))
                self._drop(client)

    # --- introspection -------------------------------------------------------------

    def metrics(self) -> Message:
        """Numbers for /ops and /metrics."""
        with self.lock:
            queued = [c.queue.qsize() for c in self.clients.values()]
            gauges = {
                "clients": len(self.clients),
                "rooms": sum(1 for r in self.rooms.values() if r),
                "leases": len(self.leases),
                "drags": len(self.drags),
                "seq": self.seq,
                "queued_now": sum(queued),
                "deepest_queue_now": max(queued, default=0),
            }
        return gauges | dict(self.counters)

    def status(self) -> Message:
        with self.lock:
            return {
                "seq": self.seq,
                "clients": [
                    c.public(self.leases) | {"rooms": sorted(c.rooms)}
                    for c in self.clients.values()
                ],
                "leases": [
                    {
                        "key": k,
                        "client": v.client,
                        "expires_in": round(v.expires - time.monotonic(), 1),
                    }
                    for k, v in self.leases.items()
                ],
            }
