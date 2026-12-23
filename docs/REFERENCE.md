# Reference

Every command and every web address. Generated from the code by
`uv run treeeeeeeeeeeello reference --write`: edit the help texts, not this file.
The guides explain how to use them together: [USING](USING.md),
[BOARDS](BOARDS.md), [MODELS](MODELS.md), [OPERATIONS](OPERATIONS.md).

## Commands

Before the command: `--config FILE`, `--data-dir DIR`, `--env-file FILE` (see [CONFIGURATION](CONFIGURATION.md)).

### `account`

Every board this token can see on Trello, and whether it is mirrored here.

`treeeeeeeeeeeello account`

- `--json`: Emit JSON instead of a table.

### `auth-url`

Print the URL that grants a read-only token for API_KEY.

`treeeeeeeeeeeello auth-url`

- `--expiration EXPIRATION`: 1hour, 1day, 30days, or never. (default: never)

### `whoami`

Verify credentials and show the member they belong to.

`treeeeeeeeeeeello whoami`

- `--json`: Emit JSON instead of a table.

### `workspaces`

List Trello workspaces this token can read (use `name` in your config).

`treeeeeeeeeeeello workspaces`

- `--json`: Emit JSON instead of a table.

### `demo`

Make a demo store: three boards of a small moon colony, busy as of today, with history, boards made by rules, pins and local edits. Your own store is not touched.

`treeeeeeeeeeeello demo [DIRECTORY]`

- `[DIRECTORY]`: A new data dir for it.
- `--check`: Only check the demo's own files.

### `fetch-all`

Sync workspaces into the local store (incremental unless --full).

`treeeeeeeeeeeello fetch-all`

- `--workspace WORKSPACE`: Workspace name from the config file (repeatable; default: all configured).
- `--full, --no-full`: Refetch every board and all actions, ignoring cursors.
- `--board BOARD`: Limit to board id/shortLink/name (repeatable).
- `--attachments, --no-attachments`: Download uploaded attachment files (default: from config).
- `--json`: Emit JSON instead of a table.

### `sync`

Alias for fetch-all.

`treeeeeeeeeeeello sync`

- `--workspace WORKSPACE`: Workspace name from the config file (repeatable; default: all configured).
- `--full, --no-full`: Refetch every board and all actions, ignoring cursors.
- `--board BOARD`: Limit to board id/shortLink/name (repeatable).
- `--attachments, --no-attachments`: Download uploaded attachment files (default: from config).
- `--json`: Emit JSON instead of a table.

### `backup`

Consistent copy of the local store (and attachment files) into another data dir.

`treeeeeeeeeeeello backup DEST`

- `DEST`: Target data dir (e.g. data/sandbox); usable with --data-dir.
- `--attachments, --no-attachments`

### `rebuild`

Regenerate current-state tables from the append-only ledger.

`treeeeeeeeeeeello rebuild`

### `doctor`

Check the installation: setup, store, sync, files, machine, models (exit 1 if anything fails).

`treeeeeeeeeeeello doctor`

- `--deep`: Also read every byte: full integrity_check, attachment checksums, every recorded model call (slower).
- `--json`: Emit JSON instead of a table.

### `status`

Object counts, recent sync runs, and per-board sync cursors.

`treeeeeeeeeeeello status`

- `--json`: Emit JSON instead of a table.

### `attachments`

Uploaded attachments and whether each file is stored locally (stored / missing / failed).

`treeeeeeeeeeeello attachments`

- `--missing`: Only files not stored locally.
- `--json`: Emit JSON instead of a table.

### `calls`

API calls made by a sync run, with rate-limit headroom per call.

`treeeeeeeeeeeello calls`

- `--run RUN`: Sync run id (default: latest).
- `--limit LIMIT`: (default: 50)
- `--json`: Emit JSON instead of a table.

### `history`

Every recorded version of one object and which fields changed.

`treeeeeeeeeeeello history KIND REF [A] [B]…`

- `KIND`: board, list, card, label, checklist, custom_field, action, ...
- `REF`: Id; for board/list/card/label/member any ref form works.
- `[A] [B]…`: With --diff: one version (against the one before it) or two, by their seq.
- `--diff`: What each version changed, field by field.
- `--raw RAW`: Print the JSON recorded as this version (its seq).
- `--json`: Emit JSON instead of a table.

### `boards`

Boards in the local store.

`treeeeeeeeeeeello boards`

- `--all`: Include closed boards.
- `--json`: Emit JSON instead of a table.

### `lists`

Lists in board order (all boards unless --board).

`treeeeeeeeeeeello lists`

- `--board BOARD`: Board: id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex).
- `--all`: Include archived lists.
- `--json`: Emit JSON instead of a table.

### `cards`

Cards matching every given filter. The `ref` column feeds `card <ref>`.

`treeeeeeeeeeeello cards`

- `--board BOARD`: Board: id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex).
- `--list LIST_`: List: id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex). Scoped by --board.
- `--label LABEL`: Label name, color, or id. Scoped by --board.
- `--member MEMBER`: Member username, full name, or id.
- `--search SEARCH`: Substring of name or description.
- `--status STATUS_`: open | archived | closed-board | all | overdue | due-complete (default: open)
- `--limit LIMIT`
- `--json`: Emit JSON instead of a table.

### `search`

Search cards, boards, attachment file names, and comments at once (or by meaning with --semantic).

`treeeeeeeeeeeello search Q`

- `Q`: Text or any ref form (shortLink, id, id suffix, URL, name).
- `--limit LIMIT`: (default: 25)
- `--semantic`: Search by meaning with every embedding model.
- `--template TEMPLATE`: Card text template for --semantic (T0–T5). (default: T3)
- `--json`: Emit JSON instead of a table.

### `card`

Everything known about one card.

`treeeeeeeeeeeello card SELECTOR`

- `SELECTOR`: Card: id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex).
- `--json`: Emit JSON instead of a table.

### `changes`

What changed lately: recorded versions across the store, newest first.

`treeeeeeeeeeeello changes`

- `--kind KIND`: One of: workspace, member, board, label, custom_field, list, card, checklist, action.
- `--board BOARD`: Board: id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex).
- `--run RUN`: Only what this sync or import run recorded.
- `--before BEFORE`: Continue below this version (the last page's lowest #).
- `--limit LIMIT`: (default: 50)
- `--json`: Emit JSON instead of a table.

### `sql`

Run a read-only SQL query against the local store.

`treeeeeeeeeeeello sql STATEMENT`

- `--json`: Emit JSON instead of a table.

### `export`

Export current state as nested boards → lists → cards JSON.

`treeeeeeeeeeeello export`

- `--out OUT`: Output JSON file ('-' for stdout). (default: -)

### `report`

What is there, what is alive, what is stuck (same figures as /report).

`treeeeeeeeeeeello report`

- `--workspace WORKSPACE`: Workspace id (default: all open boards).
- `--board BOARD`: Board: id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex).
- `--closed`: Closed boards instead (never mixed with open ones).
- `--cards CARDS`: List the cards behind one metric (e.g. stale:year, due:overdue, activity:2026-09:moved).
- `--grain GRAIN`: Activity periods: month or year. (default: month)
- `--json`: Emit JSON instead of a table.

### `serve`

Run the local web UI (boards, card panel, local edits, audit). The server is recorded in the process registry as web:PORT. Processes it starts itself (embedding servers) are owned by it and stopped when it exits.

`treeeeeeeeeeeello serve`

- `--host HOST`: (default: 127.0.0.1)
- `--port PORT`: (default: 8421)
- `--reload, --no-reload`: Auto-reload on code changes (development).
- `--read-only`: Audit mode: the server refuses every change.
- `--background`: Run as a managed background process (see `procs list`; stop with `procs stop web:PORT`).

### `smoke`

Open every kind of page and report anything broken (exit 1 on failures).

`treeeeeeeeeeeello smoke`

- `--url URL`: A running server (default: start a managed one for this run).
- `--max-pages MAX_PAGES`: Stop after this many pages. (default: 250)
- `--per-pattern PER_PATTERN`: Examples of each kind of page (ids normalised). (default: 3)
- `--models`: Also open model-backed endpoints (queues embedding jobs).
- `--json`: Emit JSON instead of a table.

### `loadtest`

Simulate many people on one board (live socket + HTTP) and report latency, message rates and server load.

`treeeeeeeeeeeello loadtest`

- `--users USERS`: Simulated people on the board at once. (default: 50)
- `--seconds SECONDS`: How long everyone stays (after the ramp-up). (default: 30)
- `--board BOARD`: Board: id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex).
- `--url URL`: A running server (default: start a managed one for this run).
- `--cursor-hz CURSOR_HZ`: Cursor updates per second while a person is active. (default: 10)
- `--active ACTIVE`: Share of people moving their cursor at any time. (default: 0.5)
- `--view-every VIEW_EVERY`: Seconds between opening card panels, per person. (default: 20)
- `--write-every WRITE_EVERY`: Seconds between card moves per person (0: no writes). Writes change the store: use a copy (--data-dir). (default: 0)
- `--max-p95-ms MAX_P95_MS`: Fail (exit 1) if any request kind or op delivery has a p95 above this, or if anything errored.
- `--json`: Emit JSON instead of a table.

### `reference`

Every command and web address, as Markdown (for people working on this project).

`treeeeeeeeeeeello reference`

- `--write`: Rewrite docs/REFERENCE.md.
- `--check`: Exit 1 if docs/REFERENCE.md is out of date.

### storage

#### `storage size`

Bytes and rows per table and index, and every other file of this installation.

`treeeeeeeeeeeello storage size`

- `--all`: Every table and index, however small.
- `--json`: Emit JSON instead of a table.

#### `storage compact`

Compress recorded model requests and responses, losing nothing. Every body is decompressed and compared with the original before it is replaced. Works beside a running server; interrupted, the next run does the rest.

`treeeeeeeeeeeello storage compact`

- `--dry-run`: Only estimate the saving, from a sample.
- `--json`: Emit JSON instead of a table.

#### `storage vacuum`

Rebuild the store file without its free space. Refused while a web server or a sync uses the store, or without enough free disk.

`treeeeeeeeeeeello storage vacuum`

- `--dry-run`: Only show what it would give back.
- `--yes, -y`: Don't ask for confirmation.
- `--json`: Emit JSON instead of a table.

### backups

#### `backups list`

Every backup, newest first: when, how big, and why it was made.

`treeeeeeeeeeeello backups list`

- `--json`: Emit JSON instead of a table.

#### `backups create`

Back up the store and attachment files into data/backups, and check the copy.

`treeeeeeeeeeeello backups create`

- `--attachments, --no-attachments`: Copy the attachment files too.
- `--json`: Emit JSON instead of a table.

#### `backups verify`

Check backups against their manifests, changing nothing (exit 1 if one is bad).

`treeeeeeeeeeeello backups verify [NAMES]…`

- `[NAMES]…`: Backup names, or directories (default: every backup).
- `--json`: Emit JSON instead of a table.

#### `backups prune`

Delete old scheduled backups: never others, and never the newest good one.

`treeeeeeeeeeeello backups prune`

- `--keep KEEP`: Scheduled backups to keep (default: backup_keep in config).
- `--yes, -y`: Don't ask first.
- `--json`: Emit JSON instead of a table.

#### `backups restore`

Replace the live store with a backup. The current one is backed up first, and put back if anything fails. Stop the web server before.

`treeeeeeeeeeeello backups restore NAME`

- `NAME`: Backup name, or a directory made by `backup DEST`.
- `--yes, -y`: Don't ask first.
- `--json`: Emit JSON instead of a table.

#### `backups schedule`

Last and next automatic sync and backup, and the last failure of each.

`treeeeeeeeeeeello backups schedule`

- `--json`: Emit JSON instead of a table.

### spec

#### `spec download`

Fetch the newest API description, used instead of the included one.

`treeeeeeeeeeeello spec download`

#### `spec paths`

GET endpoints, optionally filtered by substring.

`treeeeeeeeeeeello spec paths [CONTAINS]`

- `--spec SPEC_FILE`: OpenAPI JSON (default: newest in ./priv/).
- `--json`: Emit JSON instead of a table.

#### `spec params`

Query/path parameters of a GET endpoint.

`treeeeeeeeeeeello spec params PATH`

- `--spec SPEC_FILE`: OpenAPI JSON (default: newest in ./priv/).
- `--json`: Emit JSON instead of a table.

#### `spec schema`

List object schemas, or the fields of one (e.g. Card, Board, Action).

`treeeeeeeeeeeello spec schema [NAME]`

- `--spec SPEC_FILE`: OpenAPI JSON (default: newest in ./priv/).
- `--json`: Emit JSON instead of a table.

### local

#### `local pending`

Fields where local state differs from the Trello mirror.

`treeeeeeeeeeeello local pending`

- `--board BOARD`: Board: id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex).
- `--json`: Emit JSON instead of a table.

#### `local ops`

The append-only local edit log, newest first.

`treeeeeeeeeeeello local ops`

- `--limit LIMIT`: (default: 50)
- `--json`: Emit JSON instead of a table.

#### `local edit`

Edit a card locally.

`treeeeeeeeeeeello local edit CARD`

- `CARD`: Card: id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex), or a local-… id.
- `--name NAME`
- `--description DESCRIPTION`
- `--list LIST_`: Move to this list (ref; scoped to the card's board).
- `--position POSITION`: Place in the list, 1 = top (default with --list: the bottom).
- `--archive, --unarchive`

#### `local tick`

Mark a checklist item complete.

`treeeeeeeeeeeello local tick ITEM`

- `ITEM`: Checklist item: id, or its name together with --card.
- `--card CARD`: The item's card: id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex).

#### `local untick`

Mark a checklist item not complete.

`treeeeeeeeeeeello local untick ITEM`

- `ITEM`: Checklist item: id, or its name together with --card.
- `--card CARD`: The item's card: id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex).

#### `local bulk`

Archive, unarchive, move or note many cards at once. Name the cards, pipe them in, or choose them with the filters of `cards` (which match cards as Trello has them). Each card gets its own op; cards that can't take the step are skipped with the reason, and the undo command for the whole step is printed. Exits 1 if no card could take it.

`treeeeeeeeeeeello local bulk STEP [CARDS]…`

- `STEP`: What to do to each card: archive, unarchive, move, note.
- `[CARDS]…`: Cards: id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex), or a local-… id. '-' reads them from stdin, one per line or as printed by `cards --json`.
- `--to TO`: move: the list to move to (id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex)).
- `--text TEXT`: note: its text.
- `--board BOARD`: Board: id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex).
- `--list LIST_`: Choose cards as `cards --list` does.
- `--label LABEL`: Choose cards as `cards --label` does.
- `--member MEMBER`: Choose cards as `cards --member` does.
- `--search SEARCH`: Choose cards as `cards --search` does.
- `--status STATUS_`: Choose cards as `cards --status` does (default: open; for unarchive: archived).
- `--limit LIMIT`: At most this many of the filtered cards.
- `--dry-run`: List the cards and change nothing.
- `--yes, -y`: Don't ask.
- `--json`: Emit JSON instead of a table.

#### `local undo`

Revert several ops at once, such as one bulk step. Newest first; ops already reverted are skipped. Exits 1 if nothing was reverted.

`treeeeeeeeeeeello local undo OP...…`

- `OP...…`: Op ids (12) or ranges of them (12-40).
- `--json`: Emit JSON instead of a table.

#### `local add`

Create a local-only card at the bottom of a list.

`treeeeeeeeeeeello local add LIST NAME`

- `LIST`: List: id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex).
- `--board BOARD`: Board: id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex).

#### `local note`

Attach a local note to a card.

`treeeeeeeeeeeello local note CARD TEXT`

- `CARD`: Card: id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex), or a local-… id.

#### `local revert`

Revert one local op (by appending a revert op).

`treeeeeeeeeeeello local revert OP_ID`

#### `local repair`

Rewrite the local patch table from the op log (when `doctor` says they disagree).

`treeeeeeeeeeeello local repair`

#### `local reset`

Revert every local edit on a card, returning it to Trello's state.

`treeeeeeeeeeeello local reset CARD`

- `CARD`: Card: id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex), or a local-… id.

### plugins

#### `plugins list`

Available plugins (built-in and installed via entry points).

`treeeeeeeeeeeello plugins list`

- `--json`: Emit JSON instead of a table.

#### `plugins run`

Run one plugin over cards in scope; the run and its results are recorded.

`treeeeeeeeeeeello plugins run NAME`

- `--param, -p PARAM`: key=value (TOML value), repeatable.
- `--board BOARD`: Board scope: id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex) (repeatable).
- `--status STATUS_`: open | archived | closed-board | all (default: open)
- `--limit LIMIT`: (default: 25)
- `--json`: Emit JSON instead of a table.

#### `plugins runs`

Recorded plugin runs with provenance (input snapshot, params).

`treeeeeeeeeeeello plugins runs`

- `--limit LIMIT`: (default: 30)
- `--json`: Emit JSON instead of a table.

#### `plugins results`

Results of one recorded run.

`treeeeeeeeeeeello plugins results RUN_ID`

- `--limit LIMIT`
- `--json`: Emit JSON instead of a table.

### synth

#### `synth define`

Create or update (append a new version of) a synthetic workspace definition.

`treeeeeeeeeeeello synth define NAME`

- `--file, -f FILE`: TOML definition (see `synth example`).

#### `synth seed`

Define the starter synthetic workspaces (only if none exist yet).

`treeeeeeeeeeeello synth seed`

#### `synth example`

Print an annotated example definition.

`treeeeeeeeeeeello synth example`

#### `synth list`

Synthetic workspaces and their latest build.

`treeeeeeeeeeeello synth list`

- `--retired`: List the retired boards instead.
- `--json`: Emit JSON instead of a table.

#### `synth build`

Run the definition's plugins and append a fresh set of placements.

`treeeeeeeeeeeello synth build NAME`

#### `synth show`

The latest build's lists and cards, each with the reason it was placed. Pinned cards are marked with the column the rules chose.

`treeeeeeeeeeeello synth show NAME`

- `--json`: Emit JSON instead of a table.

#### `synth pin`

Pin a card to a column of a rule-defined board (kept across rebuilds; your real boards don't change), or unpin it by leaving the column out.

`treeeeeeeeeeeello synth pin NAME CARD [COLUMN]`

- `CARD`: id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex)
- `[COLUMN]`: Column to pin it to (omit to unpin).

#### `synth unpin`

Take pins off cards, including pins the board can't show (`synth pins` lists them).

`treeeeeeeeeeeello synth unpin NAME [CARDS]…`

- `[CARDS]…`: id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex)
- `--all`: Take every pin of the board off.
- `--yes, -y`: Don't ask for confirmation.

#### `synth pins`

Every pin of a board: its column, what the rules chose, who pinned it and when, and why a pin has no effect (e.g. the rules no longer select the card).

`treeeeeeeeeeeello synth pins NAME`

- `--json`: Emit JSON instead of a table.

#### `synth toml`

Print a board's definition, ready for `synth define -f`.

`treeeeeeeeeeeello synth toml NAME`

- `--version VERSION`: An earlier version (see `synth history`).
- `--json`: Emit JSON instead of a table.

#### `synth edit`

Open a board's definition in $VISUAL or $EDITOR; it is checked before it is saved as a new version. A name that doesn't exist yet starts from the example.

`treeeeeeeeeeeello synth edit NAME`

#### `synth history`

Every version of a board, newest first, with what it changed in words.

`treeeeeeeeeeeello synth history NAME`

- `--json`: Emit JSON instead of a table.

#### `synth diff`

What changed between two versions of a board's definition (default: the last change).

`treeeeeeeeeeeello synth diff NAME [OLD] [NEW]`

- `[OLD]`: Version (default: the one before NEW).
- `[NEW]`: Version (default: the current one).
- `--json`: Emit JSON instead of a table.

#### `synth restore`

Go back to an earlier version. It is stored as a new version, so this can be undone.

`treeeeeeeeeeeello synth restore NAME VERSION`

- `VERSION`: Version from `synth history`.

#### `synth retire`

Hide a board from every list. Everything about it is kept; `synth unretire` brings it back.

`treeeeeeeeeeeello synth retire NAME`

#### `synth unretire`

Bring a retired board back to the lists.

`treeeeeeeeeeeello synth unretire NAME`

#### `synth compare`

A snapshot board against its cards now: what left, what is active, and for each new card the nearest topics from stored vectors (a suggestion, never a placement).

`treeeeeeeeeeeello synth compare NAME`

- `--embed`: First compute missing vectors of new cards (may start the embedding server).
- `--json`: Emit JSON instead of a table.

#### `synth topic list`

The topics of a snapshot board, with the cards in each.

`treeeeeeeeeeeello synth topic list NAME`

- `--json`: Emit JSON instead of a table.

#### `synth topic rename`

Give a topic another name.

`treeeeeeeeeeeello synth topic rename NAME TOPIC NEW_NAME`

#### `synth topic merge`

Move every card of TOPIC into another topic; TOPIC disappears.

`treeeeeeeeeeeello synth topic merge NAME TOPIC INTO`

#### `synth topic split`

Start a new topic with these cards, taken out of the topics they are in.

`treeeeeeeeeeeello synth topic split NAME NEW_TOPIC CARDS…`

- `CARDS…`: id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex)

#### `synth topic move`

Move a card to another topic of a snapshot board, or out of every topic.

`treeeeeeeeeeeello synth topic move NAME CARD [TOPIC]`

- `CARD`: id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex)
- `[TOPIC]`: An existing topic (omit to take it out of every topic).
- `--position POSITION`: Place in the topic, from 1 (default: last).

### chat

#### `chat status`

Is a server running or would one be started, what does it serve, and what would the memory guard decide right now. Starts nothing.

`treeeeeeeeeeeello chat status`

- `--json`: Emit JSON instead of a table.

#### `chat test`

Send one tiny fixed prompt (no card data) and show the answer and its latency. May start the configured server, after the memory check, and stops it again.

`treeeeeeeeeeeello chat test`

- `--json`: Emit JSON instead of a table.

### models

#### `models calls`

Recorded model calls, newest first. `models call ID` shows one in full.

`treeeeeeeeeeeello models calls`

- `--run RUN`: Only calls made by this plugin run.
- `--card CARD`: Only calls that included this card: id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex).
- `--limit LIMIT`: (default: 50)
- `--json`: Emit JSON instead of a table.

#### `models call`

One model call exactly as sent and received: URL, headers, request body, response body.

`treeeeeeeeeeeello models call CALL_ID`

- `--json`: Emit JSON instead of a table.

#### `models reference`

The model's own published config via its reference implementation (isolated, pinned env).

`treeeeeeeeeeeello models reference MODEL`

- `MODEL`: Hugging Face repo of the reference model, e.g. Qwen/Qwen3-Embedding-0.6B.
- `--trust-remote-code, --no-trust-remote-code`: Required by some models' own code (e.g. nomic).
- `--json`: Emit JSON instead of a table.

#### `models profile-text`

Length profile of what would be embedded: titles, descriptions, comments, attachments.

`treeeeeeeeeeeello models profile-text`

- `--board BOARD`: Board scope: id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex) (repeatable).
- `--status STATUS_`: open | archived | closed-board | all (default: open)
- `--json`: Emit JSON instead of a table.

#### `models replay`

Resend a recorded request exactly as it was sent. For an embedding call: which inputs come back invalid (null/NaN). For a chat call: the old and the new answer. Replays are recorded like any other call.

`treeeeeeeeeeeello models replay CALL_ID`

- `CALL_ID`: A recorded call (`models calls`).
- `--split, --no-split`: Also send each input on its own, to see if the batch matters.
- `--batch, --no-batch`: Send the whole batch (--no-batch with --split: inputs one by one only, in order).
- `--only ONLY`: Only these input indices, in this order (e.g. 11,0,10).
- `--compare, --no-compare`: Cosine of each replayed vector to the originally recorded one.
- `--json`: Emit JSON instead of a table.

#### `models verify`

Audit every stored embedding against the verbatim response recorded in model_calls.

`treeeeeeeeeeeello models verify`

- `--json`: Emit JSON instead of a table.

### embed

#### `embed serve`

Start llama-server for each profile (idempotent; waits until healthy).

`treeeeeeeeeeeello embed serve [PROFILES]…`

- `[PROFILES]…`: Profile names (default: all configured).
- `--server-arg SERVER_ARG`: Extra llama-server flag for this start (repeatable; for experiments; permanent ones go in the profile's server_args).

#### `embed stop`

Stop llama-server processes started by `embed serve`.

`treeeeeeeeeeeello embed stop [PROFILES]…`

- `[PROFILES]…`: Profile names (default: all configured).

#### `embed status`

Configured embedding profiles and whether their servers are up.

`treeeeeeeeeeeello embed status`

- `--json`: Emit JSON instead of a table.

#### `embed cards`

Pre-compute card embeddings (only new or changed text is sent; every call recorded).

`treeeeeeeeeeeello embed cards`

- `--profile PROFILE_NAME`: Profile (default: [embedding] default).
- `--template TEMPLATE`: Card text T0–T5, or sub-documents U-mean / U-head / U-mean/md / U-mean/md512c (see `embed templates`). (default: T3)
- `--purpose PURPOSE`: document | clustering (default: document)
- `--board BOARD`: Board scope: id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex) (repeatable).
- `--status STATUS_`: open | archived | closed-board | all (default: open)
- `--skip-long, --no-skip-long`: Leave out cards whose text exceeds the model's context instead of failing.
- `--json`: Emit JSON instead of a table.

#### `embed coverage`

How many cards have a vector of their current text, per profile and template; `embed cards` brings the stale and missing ones up to date.

`treeeeeeeeeeeello embed coverage`

- `--board BOARD`: Board scope: id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex) (repeatable).
- `--status STATUS_`: open | archived | closed-board | all (default: open)
- `--json`: Emit JSON instead of a table.

#### `embed templates`

Card text compositions (T0–T5), optionally rendered for one card exactly as embedded.

`treeeeeeeeeeeello embed templates`

- `--card CARD`: Show a card's exact text under each template: id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex).
- `--json`: Emit JSON instead of a table.

#### `embed units`

Sub-documents: per-kind totals, or one card's chunks with spans, tokens and text.

`treeeeeeeeeeeello embed units`

- `--card CARD`: One card's sub-documents with exact text: id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex).
- `--profile PROFILE_NAME`: Profile (default: all).
- `--json`: Emit JSON instead of a table.

#### `embed audit`

Does each profile work? Prompts match the model's published config, llama.cpp vectors match the reference implementation on real card text, and the longest unit fits.

`treeeeeeeeeeeello embed audit [PROFILES]…`

- `[PROFILES]…`: Profile names (default: all configured).
- `--sample SAMPLE`: Real text units to compare per purpose. (default: 24)
- `--threshold THRESHOLD`: Minimum cosine between runtime and reference. (default: 0.99)
- `--json`: Emit JSON instead of a table.

### eval

#### `eval seed`

Add the starter queries (themes that recur across the boards).

`treeeeeeeeeeeello eval seed`

#### `eval run`

Rank all cards per query under every strategy (profile × template + BM25) and store the top-k. Without any embedding profile configured, only BM25 is ranked.

`treeeeeeeeeeeello eval run`

- `--profile PROFILE`: Embedding profiles (default: all).
- `--template TEMPLATE`: Strategies (default: T0 T2 T3 T5 U-mean U-head U-max).
- `--depth DEPTH`: (default: 10)

#### `eval add`

Add queries you would actually search for. They are ranked by the next `eval run`; adding a retired query again brings it back.

`treeeeeeeeeeeello eval add TEXTS…`

#### `eval queries`

The queries, and how many of the cards pooled for each are graded.

`treeeeeeeeeeeello eval queries`

- `--retired`: List the retired queries instead.
- `--json`: Emit JSON instead of a table.

#### `eval progress`

How far grading of the latest run is, and which query comes next.

`treeeeeeeeeeeello eval progress`

- `--json`: Emit JSON instead of a table.

#### `eval retire`

Leave a query out of new runs, grading and metrics; its grades are kept.

`treeeeeeeeeeeello eval retire QUERY`

- `QUERY`: Query number or exact text.

#### `eval unretire`

Use a retired query again.

`treeeeeeeeeeeello eval unretire QUERY`

- `QUERY`: Query number or exact text.

#### `eval candidates`

The cards to grade for a query, blind: in shuffled order, without saying which strategies found them. Grade them with `eval judge` or `eval grade`.

`treeeeeeeeeeeello eval candidates QUERY`

- `QUERY`: Query number or exact text.
- `--run RUN`: Eval run (default: latest).
- `--json`: Emit JSON instead of a table.

#### `eval judge`

Record one grade. Grading a card again replaces its grade; both stay recorded.

`treeeeeeeeeeeello eval judge QUERY CARD GRADE`

- `QUERY`: Query number or exact text.
- `CARD`: id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex)
- `GRADE`: 0 not, 1 partly, 2 relevant.

#### `eval grade`

Grade the pooled cards one key at a time, blind, as on the web's /eval page. 0 not relevant, 1 partly, 2 relevant, s skip, b back, q quit. Every grade is saved at once, so you can stop at any time.

`treeeeeeeeeeeello eval grade [QUERY]`

- `[QUERY]`: Query number or exact text (default: all, in turn).
- `--run RUN`: Eval run (default: latest).

#### `eval metrics`

Per-strategy recall@10, MRR, nDCG@10 from your judgments (unjudged = not relevant), and how many queries they rest on.

`treeeeeeeeeeeello eval metrics`

- `--run RUN`: Eval run (default: latest).
- `--by-query`: Every strategy on every graded query.
- `--query QUERY`: Only this query (number or exact text).
- `--json`: Emit JSON instead of a table.

### cluster

#### `cluster sweep`

Run every clustering setting in the grid on the same card vectors; record and rank them. Shape (clusters, noise %, largest %), silhouette (cosine, clustered cards), NMI with Trello lists (weak external signal), stability (ARI vs 80% subsamples). Printed rows: HDBSCAN settings with noise ≤ 50%, most stable first; open /explore to read the clusters of any setting.

`treeeeeeeeeeeello cluster sweep [PROFILES]…`

- `[PROFILES]…`: Profile names (default: all configured).
- `--template TEMPLATE`: Card vectors: U-mean/md512c (content only, default), U-mean, U-head, T0–T5. (default: U-mean/md512c)
- `--board BOARD`: Board scope: id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex) (repeatable).
- `--subsamples SUBSAMPLES`: 80% subsamples per setting for the stability score. (default: 3)
- `--top TOP`: Rows to print per profile (all are recorded). (default: 15)
- `--json`: Emit JSON instead of a table.

#### `cluster sweeps`

Newest recorded sweep per profile × card text: the most stable settings within the limits.

`treeeeeeeeeeeello cluster sweeps`

- `--template TEMPLATE`: Only sweeps of this card text.
- `--max-noise MAX_NOISE`: Keep settings leaving at most this % of cards unclustered. (default: 35)
- `--max-largest MAX_LARGEST`: …and whose largest cluster holds at most this % of cards. (default: 15)
- `--top TOP`: Settings per sweep, most stable first. (default: 5)
- `--json`: Emit JSON instead of a table.

#### `cluster map`

What /explore shows for these settings: clusters with sizes, terms and typical cards, from stored vectors. --save turns it into a synthetic board.

`treeeeeeeeeeeello cluster map`

- `--profile PROFILE`: Embedding profile (default: the configured one).
- `--template TEMPLATE`: Card vectors, as for `cluster sweep`. (default: U-mean/md512c)
- `--board BOARD`: Board scope: id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex) (repeatable).
- `--method METHOD`: hdbscan | kmeans (default: hdbscan)
- `--min-cluster-size MIN_CLUSTER_SIZE`: hdbscan: smallest group you would call a topic. (default: 15)
- `--min-samples MIN_SAMPLES`: hdbscan: lower = fewer cards left out; 0 = library default. (default: 1)
- `--selection SELECTION`: hdbscan: eom | leaf (default: eom)
- `--epsilon EPSILON`: hdbscan: merge clusters closer than this. (default: 0.0)
- `--reducer REDUCER`: hdbscan: umap | pca (default: umap)
- `--dims DIMS`: hdbscan: dimensions after reducing (0: all). (default: 16)
- `--k K`: kmeans: number of clusters. (default: 8)
- `--points POINTS`: cards | subdocs (default: cards)
- `--embed`: First compute missing vectors (may start the embedding server).
- `--save SAVE`: Save this clustering as a board with this name.
- `--as MODE`: With --save: snapshot (exactly these clusters) | live (re-clusters as cards change). (default: snapshot)
- `--json`: Emit JSON instead of a table.

### interchange

#### `interchange validate`

Check a document against the schema and its references (exit 1 on errors).

`treeeeeeeeeeeello interchange validate PATH`

- `PATH`: A TIX document (\*.tix.json).
- `--json`: Emit JSON instead of a table.

#### `interchange import`

Import boards into the store: validated, idempotent, one run per import.

`treeeeeeeeeeeello interchange import PATH`

- `PATH`: A TIX document, or the input of --from.
- `--from FROM_`: Convert with this adapter first (see `interchange adapters`).
- `--option, -o OPTION`: Adapter option key=value (repeatable).
- `--dry-run`: Show what would be added, changed and removed; write nothing.
- `--json`: Emit JSON instead of a table.

#### `interchange export`

Export boards (from any source) as a TIX document.

`treeeeeeeeeeeello interchange export`

- `--board BOARD`: Board to export (repeatable): id, shortLink/URL, name (case-insensitive), or unique id suffix (≥6 hex).
- `--workspace WORKSPACE`: Every open board of this workspace id.
- `-o, --out OUT`: Output file ('-' for stdout). (default: -)
- `--key KEY`: source.key for the document (namespaces ids when imported). (default: export)
- `--mirror-only`: Leave out local edits.
- `--files, --no-files`: Copy stored attachment files next to the document.

#### `interchange adapters`

Translators available to --from (built in, and from [interchange] adapters directories).

`treeeeeeeeeeeello interchange adapters`

- `--json`: Emit JSON instead of a table.

#### `interchange convert`

Translate a source into a TIX document (validated before it is written).

`treeeeeeeeeeeello interchange convert PATH`

- `PATH`: The adapter's input: a file or a folder.
- `--from FROM_`: Adapter (see `interchange adapters`).
- `--option, -o OPTION`: Adapter option key=value (repeatable).
- `--out OUT`: Output file ('-' for stdout). (default: -)

#### `interchange check`

Conformance: convert, validate, deterministic, import, idempotent, rebuild, round trip, pages (exit 1 on failure).

`treeeeeeeeeeeello interchange check ADAPTER_NAME PATH`

- `ADAPTER_NAME`: Adapter to check (see `interchange adapters`).
- `PATH`: A real input for it.
- `--option, -o OPTION`: Adapter option key=value (repeatable).
- `--pages, --no-pages`: Also crawl every page of a server on the result.
- `--json`: Emit JSON instead of a table.

#### `interchange new-adapter`

Scaffold a working adapter plus a sample input it converts (then: interchange check).

`treeeeeeeeeeeello interchange new-adapter NAME`

- `NAME`: Adapter name, e.g. linear, jira-cloud.
- `--dir DIRECTORY`: Where your adapters live (add it to [interchange] adapters). (default: adapters)
- `--input INPUT_HELP`: What the adapter reads, for --help texts. (default: a JSON export)

### ops

#### `ops list`

Every operator action available with this config.

`treeeeeeeeeeeello ops list`

- `--json`: Emit JSON instead of a table.

#### `ops run`

Run one operator action here and show its result (exit 1 if it fails).

`treeeeeeeeeeeello ops run NAME`

- `--yes, -y`: Don't ask for confirmation.
- `--json`: Emit JSON instead of a table.

### jobs

#### `jobs list`

Jobs the server remembers, newest first.

`treeeeeeeeeeeello jobs list`

- `--url URL`: The web server to ask (default: the one on this data dir).
- `--json`: Emit JSON instead of a table.

#### `jobs show`

One job: its state, parameters, steps, and error with traceback.

`treeeeeeeeeeeello jobs show ID`

- `--url URL`: The web server to ask (default: the one on this data dir).
- `--json`: Emit JSON instead of a table.

#### `jobs cancel`

Cancel a job. A queued one is dropped; a running one stops at its next step (work already saved is kept). Exits 1 if it had already finished.

`treeeeeeeeeeeello jobs cancel ID`

- `--url URL`: The web server to ask (default: the one on this data dir).
- `--json`: Emit JSON instead of a table.

#### `jobs watch`

Follow jobs until they finish, one line per change. Exits 1 if one of them failed or was cancelled.

`treeeeeeeeeeeello jobs watch [ID]`

- `[ID]`: One job (default: every unfinished one).
- `--url URL`: The web server to ask (default: the one on this data dir).
- `--interval INTERVAL`: Seconds between looks. (default: 1.0)
- `--json`: One JSON object per line and change.

### procs

#### `procs list`

Every process this project started (any data dir), and unregistered ones of ours.

`treeeeeeeeeeeello procs list`

- `--json`: Emit JSON instead of a table.

#### `procs stop`

Stop managed processes (SIGTERM to the process group, SIGKILL after 10 s).

`treeeeeeeeeeeello procs stop [NAMES]…`

- `[NAMES]…`: Process names from `procs list` (e.g. web:8421).
- `--all`: Stop every registered process.
- `--owner OWNER`: Stop everything this owner started.
- `--owner-gone`: Stop processes whose owner has exited.
- `--orphans`: Also stop unregistered listeners of ours.

#### `procs logs`

The last lines of a managed process's log.

`treeeeeeeeeeeello procs logs NAME`

- `-n LINES`: Lines from the end. (default: 40)

#### `procs memory`

Available memory and every model server on this machine, as the memory guard sees them.

`treeeeeeeeeeeello procs memory`

- `--json`: Emit JSON instead of a table.

## Web addresses

### attachments

|     | Address                  | What it does                                                                  |
| --- | ------------------------ | ----------------------------------------------------------------------------- |
| GET | `/attachments`           | Every uploaded attachment and whether its file is stored here.                |
| GET | `/a/{attachment_id}`     | The attachment viewer: a dialog over the board, or a full page.               |
| GET | `/a/{attachment_id}/raw` | The stored file itself; types that could run script are served as plain text. |
| GET | `/a/{attachment_id}/run` | Sandboxed live preview of a .tsx/.jsx attachment (see web/runner.py).         |
| GET | `/assets/highlight.css`  | Colours for highlighted code, light and dark.                                 |

### audit

|      | Address               | What it does                                                       |
| ---- | --------------------- | ------------------------------------------------------------------ |
| GET  | `/audit`              | `run` chooses whose API calls to list (default: the latest run's). |
| POST | `/ops/{op_id}/revert` | Undo one local edit, by adding a revert to the op log.             |
| GET  | `/audit/patches`      | Whether the local patches agree with the op log.                   |
| POST | `/audit/repair`       | What `local repair` does.                                          |
| GET  | `/local/badge`        | The number of pending local changes, for the top bar.              |

### backups

|      | Address                   | What it does                                                        |
| ---- | ------------------------- | ------------------------------------------------------------------- |
| GET  | `/backups`                | Every backup, and what the schedule ran last and runs next.         |
| POST | `/backups`                | Make a backup now, as a job.                                        |
| POST | `/backups/prune`          | Delete old scheduled backups: only those the user was shown.        |
| POST | `/backups/{name}/verify`  | Check one backup against its manifest, as a job.                    |
| GET  | `/backups/{name}/restore` | Only the commands: a server cannot replace the store it holds open. |

### boards

|     | Address                 | What it does                                                         |
| --- | ----------------------- | -------------------------------------------------------------------- |
| GET | `/`                     | The home page: synthetic boards, then every open board by workspace. |
| GET | `/b/{board_id}`         | One board as columns of cards.                                       |
| GET | `/b/{board_id}/columns` | The columns alone, filtered by text, label, member and status.       |

### bulk

|      | Address             | What it does                                                                                                                                                                                               |
| ---- | ------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| POST | `/cards/bulk`       | One step applied to many cards: one op per card (each broadcast live, each revertible), lease-checked per card. Cards that can't take the step are skipped with the reason; the op ids come back for Undo. |
| POST | `/cards/bulk/undo`  | Revert the ops of one bulk step (newest first); already-reverted ones are skipped.                                                                                                                         |
| GET  | `/cards/lists.json` | Where selected cards can be moved: the lists of their board, if they share one.                                                                                                                            |

### cards

|      | Address                   | What it does                                     |
| ---- | ------------------------- | ------------------------------------------------ |
| GET  | `/c/{card_id}`            | The card panel: everything known about one card. |
| POST | `/c/{card_id}/edit`       | Change a card's name or description locally.     |
| POST | `/c/{card_id}/archive`    | Archive or unarchive a card locally.             |
| POST | `/c/{card_id}/move-to`    | Panel move: to the bottom of another list.       |
| POST | `/c/{card_id}/move`       | Place a card between two others, as a drag does. |
| POST | `/c/{card_id}/note`       | Add a local note to a card.                      |
| POST | `/c/{card_id}/reset`      | Undo every local edit on a card.                 |
| POST | `/check/{item_id}/toggle` | Tick or untick a checklist item locally.         |
| POST | `/l/{list_id}/cards`      | Create a card that exists only here.             |

### evaluation

|      | Address                    | What it does                                                                                                 |
| ---- | -------------------------- | ------------------------------------------------------------------------------------------------------------ |
| GET  | `/eval`                    | Retrieval evaluation: queries, grading progress, and metrics per strategy.                                   |
| POST | `/eval/run`                | A new eval run as a background job; the page reloads when it finishes.                                       |
| GET  | `/eval/{query_id}`         | Grade one query's pooled results, blind.                                                                     |
| GET  | `/eval/{query_id}/metrics` | How every strategy did on one query. Names strategies, so it is a page of its own and never part of grading. |
| POST | `/eval/{query_id}/judge`   | Record a grade (0, 1 or 2) for one card.                                                                     |
| POST | `/eval/seed`               | Add the starter queries to a store that has none.                                                            |
| POST | `/eval/queries`            | Add a query.                                                                                                 |
| POST | `/eval/{query_id}/retire`  | Leave a query out of new runs, grading and metrics, or use it again.                                         |

### explore

|      | Address                 | What it does                                                                                                                                                                                                          |
| ---- | ----------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| GET  | `/explore`              | The cluster explorer: a map of cards by meaning, and each cluster's members.                                                                                                                                          |
| POST | `/explore/board`        | Turn the explorer's current view into a synthetic board and open it. live: a board defined by these parameters (re-clusters as cards change); snapshot: the current readout frozen (each card pinned to its cluster). |
| GET  | `/explore/data.json`    | Map points and clusters for one set of settings (202 while the job runs).                                                                                                                                             |
| GET  | `/explore/compare.json` | The same cards clustered by every model, and how far the models agree.                                                                                                                                                |
| POST | `/explore/sweep`        | Run `cluster sweep` for one profile as a job (recorded in cluster_sweeps).                                                                                                                                            |
| GET  | `/explore/sweeps.json`  | Recorded parameter sweeps (`cluster sweep`), newest per profile × template × scope.                                                                                                                                   |

### exports

|      | Address                       | What it does                                         |
| ---- | ----------------------------- | ---------------------------------------------------- |
| GET  | `/exports`                    | Kept exports, and what can be exported.              |
| POST | `/exports`                    | `what` is "store", "board:<id>" or "workspace:<id>". |
| GET  | `/exports/jobs/{job_id}`      | Progress of an export being built.                   |
| GET  | `/exports/{export_id}/file`   | Download a finished export.                          |
| POST | `/exports/{export_id}/delete` | Delete a kept export.                                |

### history

|     | Address                            | What it does                                                     |
| --- | ---------------------------------- | ---------------------------------------------------------------- |
| GET | `/changes`                         | What syncs and imports recorded lately, by kind, board or run.   |
| GET | `/history/version/{seq}/raw`       | The JSON of one version, loaded when it is asked for.            |
| GET | `/history/{kind}/{object_id:path}` | Every version of one object, with what changed; compare any two. |

### jobs

|      | Address                   | What it does                                                                             |
| ---- | ------------------------- | ---------------------------------------------------------------------------------------- |
| GET  | `/jobs`                   | Every recent job, and the processes this project started.                                |
| GET  | `/jobs/badge`             | Running and failed jobs, for the top bar.                                                |
| GET  | `/jobs/list.json`         | Every remembered job, newest first (`jobs list` and `jobs watch` read this).             |
| GET  | `/jobs/{job_id}.json`     | One job's state, and its result once done.                                               |
| POST | `/jobs/{job_id}/cancel`   | Cancel a job: at once if queued, at its next step if running.                            |
| GET  | `/jobs/{job_id}/progress` | Self-refreshing progress fragment; with ?reload=1 the page reloads when the job is done. |
| GET  | `/jobs/{job_id}`          | One job with every step, its timing, and the traceback if it failed.                     |

### live

|           | Address             | What it does                                                            |
| --------- | ------------------- | ----------------------------------------------------------------------- |
| WEBSOCKET | `/live`             | Presence, field leases, drags, cursors and committed changes (LIVE.md). |
| GET       | `/live/status.json` | Who is connected, to which rooms, holding which leases.                 |

### models

|      | Address                        | What it does                                                                                                                                      |
| ---- | ------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------- |
| GET  | `/models`                      | Every recorded model call.                                                                                                                        |
| POST | `/models/verify`               | Check every stored vector against the recorded responses, as a job.                                                                               |
| GET  | `/models/embeddings`           | Embedding models, their coverage and audits, the chat model, and memory.                                                                          |
| GET  | `/models/embeddings/coverage`  | How many cards have current vectors (a job: it reads every card's text).                                                                          |
| GET  | `/models/chat`                 | The chat model and the memory guard. Its own fragment, because it asks the configured server for its model names (at most chat.STATUS_TIMEOUT_S). |
| POST | `/models/actions/{name}`       | Start or stop an embedding server, or test the chat model: an operator action, run from here so that this page shows its result.                  |
| POST | `/models/embeddings/embed`     | Embed the open cards whose current text has no vector yet.                                                                                        |
| POST | `/models/embeddings/audit`     | Check a model's prompts and vectors against its reference, as a job.                                                                              |
| POST | `/models/embeddings/lengths`   | How many real texts exceed each model's context, as a job.                                                                                        |
| POST | `/models/embeddings/reference` | The published config of a configured profile's reference model.                                                                                   |
| GET  | `/models/{call_id}`            | One model call exactly as sent and received.                                                                                                      |
| POST | `/models/{call_id}/replay`     | Send the call again (its server is started if needed, after the memory guard).                                                                    |
| GET  | `/c/{card_id}/models`          | What models saw of one card, for the card panel.                                                                                                  |
| GET  | `/c/{card_id}/embedding-text`  | Exactly what one model is sent for a card: each template and each sub-document, with the model's own prompt in front.                             |
| GET  | `/runs`                        | Every plugin run.                                                                                                                                 |
| GET  | `/runs/{run_id}`               | One plugin run: parameters, the data it saw, results per card, its model calls.                                                                   |

### ops

|      | Address              | What it does                                                                                                                      |
| ---- | -------------------- | --------------------------------------------------------------------------------------------------------------------------------- |
| GET  | `/debug/threads`     | Every thread's current stack, grouped by identical stacks (most common first): what the server is busy with right now.            |
| GET  | `/ops`               | What the server is doing now, and the operator actions.                                                                           |
| POST | `/ops/{action}`      | Run one operator action as a job (the same ones as `ops run`).                                                                    |
| GET  | `/ops/doctor`        | The last health checks run from the web.                                                                                          |
| GET  | `/ops.json`          | The figures of /ops as JSON.                                                                                                      |
| GET  | `/metrics`           | The figures of /ops for Prometheus.                                                                                               |
| GET  | `/procs`             | The table; with ?job= also the progress or error of that stop request.                                                            |
| POST | `/procs/{name}/stop` | Stop one process this project started.                                                                                            |
| POST | `/procs/stop`        | Stop everything one owner started, everything whose owner is gone, or the orphans. Never this server itself.                      |
| GET  | `/procs/{name}/logs` | The end of a registered process's log. The file is the one its registry record names; nothing in the request can point elsewhere. |
| GET  | `/healthz`           | Answers 200 while the server is up.                                                                                               |

### plugins

|      | Address                  | What it does                                                                                                                |
| ---- | ------------------------ | --------------------------------------------------------------------------------------------------------------------------- |
| GET  | `/plugins`               | Every plugin with its parameters, and a form to run it.                                                                     |
| POST | `/plugins/{name}/run`    | Run a plugin as a job, then open the recorded run. Mistakes in the parameters are answered here, before anything is queued. |
| GET  | `/plugins/jobs/{job_id}` | Progress of a run started here; opens the run's page when it is done.                                                       |

### reports

|     | Address             | What it does                                                           |
| --- | ------------------- | ---------------------------------------------------------------------- |
| GET | `/report`           | The report for everything, one workspace, one board, or closed boards. |
| GET | `/report/cards`     | The cards behind one number of the report.                             |
| GET | `/report/cards.csv` | The same cards as CSV.                                                 |

### search

|     | Address            | What it does                                                                   |
| --- | ------------------ | ------------------------------------------------------------------------------ |
| GET | `/r/{ref}`         | Jump to a board or card by any ref form (shortLink, URL, name, id suffix).     |
| GET | `/search`          | Global search: an exact ref jumps straight there; anything else lists matches. |
| GET | `/search/semantic` | Semantic results from every embedding profile, side by side (lazy-loaded).     |

### similar

|     | Address                | What it does                                                                                                                                                                                                                                                                |
| --- | ---------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| GET | `/c/{card_id}/similar` | Similar cards, remembered per card: opening a panel shows the last result at once (with its age) unless the card's own text changed or it is older than SIMILAR_TTL_S. Only then (or on Refresh) are the models asked again, so opening panels never floods the model lane. |

### sources

|      | Address                        | What it does                                                                                                                                        |
| ---- | ------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------- |
| GET  | `/sources`                     | Where boards come from, importing a file, and the adapters.                                                                                         |
| POST | `/sources/upload`              | Keep the file, then preview what importing it would do (a job).                                                                                     |
| GET  | `/sources/preview/{upload_id}` | A dry run of importing an upload: what would be added, changed, removed.                                                                            |
| POST | `/sources/import/{upload_id}`  | Import an upload (again): one audited run, under the sync lock.                                                                                     |
| GET  | `/sources/imported/{job_id}`   | The result of an import.                                                                                                                            |
| POST | `/sources/check`               | Run the conformance check on a sample, as a job. The sample is only read: it is converted and imported in a throwaway folder, never into the store. |
| GET  | `/sources/checked/{job_id}`    | The result of an adapter check.                                                                                                                     |

### spec

|     | Address | What it does                      |
| --- | ------- | --------------------------------- |
| GET | `/spec` | The saved Trello API description. |

### storage

|     | Address         | What it does                                                         |
| --- | --------------- | -------------------------------------------------------------------- |
| GET | `/storage`      | Each visit measures anew: `at` tells its polls from another visit's. |
| GET | `/storage/size` | The size of every table, index and folder, measured as a job.        |

### sync

|      | Address           | What it does                                                              |
| ---- | ----------------- | ------------------------------------------------------------------------- |
| POST | `/sync`           | Start a sync of every configured workspace.                               |
| GET  | `/sync/status`    | How the current or last sync is doing.                                    |
| GET  | `/schedule.json`  | Last and next automatic sync and backup, and the last failure of each.    |
| GET  | `/schedule/badge` | A warning in the top bar while an automatic sync or backup keeps failing. |

### synthetic

|      | Address                             | What it does                                                                                                                                            |
| ---- | ----------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------- |
| GET  | `/synthetic`                        | Every synthetic board, the retired ones apart.                                                                                                          |
| GET  | `/synthetic/new`                    | Write a new synthetic board.                                                                                                                            |
| GET  | `/s/{name}/edit`                    | Edit a synthetic board's definition.                                                                                                                    |
| POST | `/synthetic`                        | Validate and store a definition; errors re-render the editor inline.                                                                                    |
| GET  | `/s/{name}`                         | Opening a synthetic board rebuilds it first if its definition or the boards changed since the last build (lazy; read-only mode never writes).           |
| POST | `/s/{name}/build`                   | Rebuild a synthetic board now, as a job.                                                                                                                |
| POST | `/s/{name}/pin`                     | Pin a card to a column of a rule-defined board; without `to`, unpin it.                                                                                 |
| POST | `/s/{name}/curate`                  | One curation step (rename, merge, split, move) = a new definition version. Moves keep the page as it is (the tile already moved); the others reload it. |
| POST | `/s/{name}/restore/{definition_id}` | Make an earlier version of a board current again.                                                                                                       |
| GET  | `/s/{name}/history`                 | A snapshot board's curation steps, in words.                                                                                                            |
| GET  | `/s/{name}/compare`                 | A snapshot against the cards as they are now.                                                                                                           |
| POST | `/s/{name}/compare/embed`           | Compute the missing vectors of cards new since the snapshot (a visible job).                                                                            |
| GET  | `/s/{name}/versions`                | Every version in words, and the difference between two of them.                                                                                         |
| POST | `/s/{name}/retire`                  | Hide a board from every list, or bring it back; nothing is deleted.                                                                                     |
| GET  | `/s/{name}/pins`                    | Every pin of a board, including those the board itself can't show.                                                                                      |
| POST | `/s/{name}/unpin`                   | Take the pins of `card`s off, or with `every` all of them.                                                                                              |
