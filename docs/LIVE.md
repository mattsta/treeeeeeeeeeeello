# Live boards: shared state between everyone on the same view

Several people (browser tabs) on one server see each other live: who is here,
which card each has open, who is editing what, a card being dragged while it
is dragged, cursors, and every committed change as it happens. Nobody can
overwrite a field someone else is actively editing.

The design is the one Trello, Linear and Figma use, not a CRDT: **the server is
the authority**, every committed change is an op in the append-only op log
(`local_ops`), and a small in-process hub fans ops and short-lived signals out
over one WebSocket per page. Conflicts are last-writer-wins per field, and
fields someone is actively editing are protected by **leases**.

## Pieces

```
 browser tab (live.js)                       server process
 ─────────────────────                       ──────────────────────────────────────────────
                                             HTTP routes (sync, thread pool)
  htmx POST /c/{id}/move ──────────────────▶  ├─ hub.check_leases(keys, client)  → 409 if held
    X-Live-Client: t-4f2a                    │  ├─ LocalLayer.update(…)            → local_ops row (seq)
                                             │  └─ hub.poke()                      (thread-safe)
                                             │
  WebSocket /live  ◀──────────────────────▶  Hub (asyncio, one per process, lock-guarded: no GIL)
    hello / join / view / lease /            │  ├─ rooms   board:<id> · card:<id>
    drag / cursor / ping                     │  ├─ clients client id → user, name, colour, rooms, open card
                                             │  ├─ leases  key → holder, expiry
                                             │  └─ tailer  reads local_ops after seq N → op messages
                                             │             (also catches CLI edits from other processes)
  ◀── op / peers / lease / drag / cursor ────┘  per-connection bounded queue (slow clients never block others)
```

- **Committed changes** are never sent by clients as messages. They go through
  the existing HTTP routes, get validated, and are written to the op log. The
  hub's tailer turns new op-log rows into `op` messages, so every writer is
  broadcast, including the CLI in another process (picked up within 1 s).
- **Signals** (presence, leases, drag, cursors) exist only in memory. They are
  relayed and never stored.

## Identity

| Thing                 | Where                                         | Lifetime     |
| --------------------- | --------------------------------------------- | ------------ |
| user id, name, colour | `localStorage` (name editable in the top bar) | per browser  |
| client id             | generated per page load                       | per tab/page |

Colour comes from the user id (a fixed 8-colour palette). This is **identity,
not authentication**: it names people on a trusted internal server. Every web
edit records the name in the op log (`actor = web:<name>`), so the audit shows
who did what.

## Messages

Client → server:

| type             | fields                                              | when                                    |
| ---------------- | --------------------------------------------------- | --------------------------------------- |
| `hello`          | client, user, name, rooms[], last_seq               | on connect and reconnect                |
| `join` / `leave` | room                                                | panel opens/closes a card (`card:<id>`) |
| `view`           | card \| null                                        | which card this tab has open (presence) |
| `lease`          | key, op: `acquire`\|`renew`\|`release`              | editing fields, dragging                |
| `drag`           | card, phase: `start`\|`over`\|`end`, list, index    | SortableJS onStart / onChange / onEnd   |
| `cursor`         | room, x, y (0–1 of the board's scroll area) \| null | pointer move, ≤ 20/s                    |
| `ping`           | —                                                   | every 15 s (keeps presence alive)       |

Server → client:

| type          | fields                                                        | meaning                                                                                 |
| ------------- | ------------------------------------------------------------- | --------------------------------------------------------------------------------------- |
| `welcome`     | client, seq, colour                                           | connected; live from `seq` on                                                           |
| `peers`       | room, peers[{client, user, name, colour, card, editing[]}]    | everyone in a room, sent to you when you join it                                        |
| `peers_delta` | room, set[peer], gone[client]                                 | who changed (joined, opened a card, started editing, renamed) or left, batched per tick |
| `cursors`     | room, moves[{by, x, y \| null}]                               | the room's cursor moves since the last tick (latest per person, at most 30)             |
| `op`          | seq, what, card, board, list, after, visible, tile (HTML), by | a committed change (after = the card it now follows)                                    |
| `lease`       | key, holder \| null                                           | a lease was taken or released                                                           |
| `denied`      | key, holder                                                   | your acquire failed: someone else holds it                                              |
| `drag`        | by, card, phase, list, index                                  | someone is dragging `card`                                                              |
| `resync`      | room, why                                                     | refetch the view (gap too large, or a Trello sync changed the mirror)                   |

## Leases: who may edit what

A lease is a short, renewable claim on one editable thing:

| key                     | taken when                           | protects               |
| ----------------------- | ------------------------------------ | ---------------------- |
| `card:<id>:name`        | typing in the title                  | name edits             |
| `card:<id>:description` | description editor open              | description edits      |
| `card:<id>:position`    | dragging the card, choosing its list | move, move-to, archive |

Rules:

1. **Active editing holds, idle editing lets go.** A client renews its lease
   every 5 s while the person is active: the field has focus, and there was
   input or focus within the last 45 s. After that it stops renewing, and the
   server expires the lease 15 s after the last renewal. Somebody idle never
   blocks others for longer than about a minute.
2. **Disconnect releases immediately.** Closing the tab, network loss, or a
   server restart drops every lease the client held.
3. **The server enforces it.** An edit route that touches a leased field
   answers `409 Conflict` ("Ada is editing the description") unless the
   request's `X-Live-Client` holds the lease. Clients disable the field and show
   who holds it, but correctness does not depend on the client.
4. **Leases cover only fields.** Notes are append-only and checklist toggles are
   atomic, so neither needs a lease. Moving a card is independent of editing its
   description.
5. **Losing a lease never loses text.** If a person resumes typing after going
   idle and someone else has taken the field meanwhile, their editor becomes
   read-only with the other person's name, and their own text stays in the box
   to copy.

```
 Ada (t-1)                         hub                           Bo (t-2)
   │ focus description               │                               │
   │── lease acquire card:9:desc ──▶ │ grant (expires +15 s)         │
   │                                 │── lease card:9:desc = Ada ──▶ │ editor disabled: "Ada is editing"
   │ typing… (renew every 5 s)       │                               │
   │── lease renew ────────────────▶ │                               │
   │                                 │        POST /c/9/edit (Bo) ◀──│ (e.g. a stale form)
   │                                 │── 409 "Ada is editing" ─────▶ │
   │ Save → POST /c/9/edit ────────▶ │ allowed: Ada holds it         │
   │                                 │ op #812 → tile + panel ─────▶ │ card updates in place
   │── lease release ──────────────▶ │── lease card:9:desc = none ─▶ │ editor enabled
```

## Live drag

Positions travel as **(list, index)**, never pixels, so they mean the same
thing on every screen size, and a message is sent only when the placeholder
changes slot (SortableJS `onChange`), so a few per second at most.

```
 Ada drags card 7                  hub                           Bo sees
   │ onStart ─ drag start 7 ───────▶ │ implicit lease card:7:position│
   │                                 │── drag start (Ada) ─────────▶ │ tile 7 dimmed, ringed in Ada's colour,
   │                                 │                               │ not draggable
   │ onChange ─ drag over L2, 3 ───▶ │── drag over L2, 3 ──────────▶ │ Ada-coloured ghost slot at L2 #3
   │ onEnd ─ POST /c/7/move ───────▶ │ op #813 (after = card 4) ────▶│ tile 7 moves after card 4
   │         drag end ─────────────▶ │── drag end, lease released ─▶ │ ghost removed
```

If Ada's tab dies mid-drag, the disconnect releases the lease and Bo's
ghost is removed.

## Applying ops on the receiving side

The server renders each op's tile once and sends the HTML to every
client in the room:

- **Board page:** replace the tile with that id, or insert it after `after`
  (at the top of the list when `after` is null). Remove it when `visible` is
  false (archived under the Open filter). Update the column counts, and flash
  the tile in the author's colour.
- **Open panel for that card:** refetch the panel, unless this tab is in the
  middle of an edit. In that case, show "Updated by Ada: reload" so nothing
  typed is lost.
- **Own echo:** ops carrying this tab's client id are skipped, because the
  author already has the result from its HTTP response.
- **Gaps:** every op has a `seq`. A reconnecting client sends its last seq.
  The hub replays from a ring buffer of the last 1,000 ops, or sends `resync`
  so the client refetches its columns.

## Performance

- One tile render and one JSON encoding per op, whatever the number of
  watchers. A page in several rooms (board and open card) gets each op once.
- Cursors and presence changes are collected per room and sent as one
  batched message per room every 100 ms. Their cost grows with rooms and
  active people, not people squared. A person joining gets the full presence
  list once; everyone else gets deltas.
- Per-connection bounded queues. If a slow client's queue fills, its volatile
  messages (cursors, drags, presence deltas) are dropped first. If ops would
  be dropped, the queue is cleared and replaced by one `resync`.
- Browsers send cursors at most every 50 ms and only when they move. Drag
  messages are sent only when the slot changes.
- Everything runs in the one server process. Scaling out would replace the
  hub's fan-out with Redis pub/sub; the message protocol stays the same.

### Measured capacity

`treeeeeeeeeeeello loadtest` simulates people on one board over the live socket
and HTTP. The run below: 655-card board, 20 s, cursors at 10 Hz for half the
people, each person opening a card panel every ~20 s and moving a card every
~10 s. One laptop ran both the load generator and the server. Latencies are
p95 in ms.

| people | board page | card panel | move (write) | op delivery to others | server CPU (100% = one core) |
| ------ | ---------- | ---------- | ------------ | --------------------- | ---------------------------- |
| 100    | 18         | 41         | 7            | 15                    | 29%                          |
| 200    | 22         | 75         | 10           | 27                    | 70%                          |
| 300    | 51         | 200        | 26           | 72                    | 156%                         |

Before the batching and query work, the same run at 100 people took 26 s
for a board page and 19 s to deliver an op.

Limits that remain:

- Model-backed features (semantic search, similar cards, the explorer) run
  as jobs one at a time behind the local embedding models. They queue under
  load and are the first thing to add capacity for.
- One process means one event loop for all sockets. Beyond a few hundred
  people, run the hub's fan-out on Redis or Postgres LISTEN/NOTIFY across
  processes.
