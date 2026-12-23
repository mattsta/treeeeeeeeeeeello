# Operating it

Keeping the mirror current, healthy and backed up. Every setting:
[CONFIGURATION.md](CONFIGURATION.md).

- [A good routine](#a-good-routine)
- [Syncing](#syncing)
- [The web server and other processes](#the-web-server-and-other-processes)
- [Health and operator actions](#health-and-operator-actions)
- [Backups and the schedule](#backups-and-the-schedule)
- [Disk space](#disk-space)
- [Capacity](#capacity)
- [When something is wrong](#when-something-is-wrong)

## A good routine

1. Turn on `[schedule]`, so the running server syncs and backs up by itself.
2. Keep a backup on another disk now and then: `backup /Volumes/usb/mirror` is a
   complete, usable copy. A backup in `data/backups` does not survive a lost disk.
3. After an upgrade, or when anything looks odd, run `doctor`. Each problem it reports
   comes with what to do.
4. Run `fetch-all --full` every few months. It catches edits to old comments, which an
   incremental sync can't see.

## Syncing

```sh
uv run treeeeeeeeeeeello fetch-all                         # all configured workspaces, incremental
uv run treeeeeeeeeeeello fetch-all --workspace family      # one workspace (repeatable)
uv run treeeeeeeeeeeello fetch-all --board "Homework"      # specific boards
uv run treeeeeeeeeeeello fetch-all --full                  # ignore cursors, refetch everything
uv run treeeeeeeeeeeello fetch-all --no-attachments        # skip attachment files (stored by default)
```

`sync` is an alias for `fetch-all`.

Everything the token can see is mirrored: closed boards too, and boards in none
of your workspaces (personal ones, those you were invited to), which sync as
`other-boards`. `include_closed_boards = false` on a workspace, or
`other_boards = false` under `[settings]`, leaves them out. A sync also notices
when a board was closed, reopened, moved or deleted.

Cards on a closed board are out of reach, so they count as neither open nor
archived. They have a report of their own (`report --closed`, or the link on
`/report`) and a status of their own (`cards --status closed-board`).

Only one sync runs at a time; a second one says so and stops. An interrupted sync
picks up at the board it had reached.

## The web server and other processes

```sh
uv run treeeeeeeeeeeello serve                  # in this terminal, http://127.0.0.1:8421
uv run treeeeeeeeeeeello serve --background     # in the background; returns once it answers
uv run treeeeeeeeeeeello serve --read-only      # the server refuses every change
uv run treeeeeeeeeeeello serve --reload         # development: restart on code changes
```

The server listens on this machine only and has **no login**. `--host 0.0.0.0` would let
anyone who can reach the port read and edit your mirror; put an authenticating proxy in
front of it first.

**Processes.** Every server this project starts (the web UI, and each
embedding model's `llama-server`) is recorded in one process registry per user
(`~/.local/state/treeeeeeeeeeeello/procs`), whichever data dir it serves, with
its pid, process group, port, owner, log file and start time. Nothing is
launched and forgotten:

```sh
uv run treeeeeeeeeeeello procs list             # what is running, healthy, since when, owned by whom
uv run treeeeeeeeeeeello procs logs web:8421    # tail a process's log
uv run treeeeeeeeeeeello procs stop web:8421    # or --all, --owner NAME, --owner-gone, --orphans
uv run treeeeeeeeeeeello procs memory           # available memory and every model server on this machine
```

A server refuses a port held by a process it did not start (and names it)
instead of killing it. A process that never becomes healthy is stopped again
and its log tail reported. Embedding servers the web UI starts on demand are
owned by it and stopped when it exits. `procs list` also reports _orphans_:
unregistered servers of ours on our ports. A model server counts as ours only
if it writes its log into one of our data dirs, so another project's
`llama-server` is never claimed, whatever model or port it uses. The same table
is on the `/jobs` and `/ops` pages, where you can also read each log and stop
processes by name or by owner, or all orphans.

## Health and operator actions

Operator actions are the same in the browser (`/ops`) and in the terminal:

```sh
uv run treeeeeeeeeeeello ops list
uv run treeeeeeeeeeeello ops run checkpoint
uv run treeeeeeeeeeeello doctor                 # exits 1 if anything fails, for scripts
uv run treeeeeeeeeeeello doctor --deep          # also reads every byte
```

- **`/ops`** (top bar) shows what the server is doing, refreshing every 3 s:

  - requests per route (count, rate, p50/p95/p99/max, errors);
  - live pages, rooms, leases, and the hub's frame, drop and resync counters;
  - jobs, store size, WAL and op log;
  - the processes table, and recent server errors with their ids.

  `/ops.json` has the same data as JSON, and `/metrics` exposes it for
  Prometheus. Requests over 500 ms are logged as slow.

- **`treeeeeeeeeeeello doctor`** checks, and says how to fix anything off:

  - setup: config, whether Trello credentials are set (never what they are), and
    the Python and SQLite versions;
  - store: schema, integrity, references and orphaned rows, the triggers that
    keep history and the op log append-only, local patches against the op log
    (`local repair` rewrites them), size, space to reclaim, WAL, and the age of
    the newest backup;
  - sync and files: last sync, each workspace whose last sync failed, and
    attachment files that are missing, changed or unknown;
  - machine: free disk, log files, processes (unhealthy, owner gone, orphans)
    and available memory;
  - models: the chat model, embedding model files (every part of a split one)
    and servers, and interrupted runs.

  `--deep` also reads every byte: a full `integrity_check`, attachment
  checksums, and every recorded model call.

  It exits 1 if anything fails. The same checks run from `/ops`, which also
  has buttons to checkpoint the WAL, take a backup (see
  [Backups and the schedule](#backups-and-the-schedule)), rebuild
  every synthetic board, start or stop each embedding server, and test the
  chat model.
  Each of these runs as a job.

- **`[server]`** in the config tunes `threads` (64), `live_tick_ms` (100),
  `lease_ttl_s` (15) and `slow_request_ms` (500). Unknown keys and
  non-positive values are refused at startup.
- **`treeeeeeeeeeeello smoke`** opens every kind of page (following links and htmx
  fragments, a few of each kind) and fails on any HTTP error, error page or
  template error. The test suite runs it against a seeded store.
- **`treeeeeeeeeeeello loadtest --max-p95-ms 150`** exits 1 if any request kind or
  op delivery has a p95 over the threshold, or if anything errored.

## Backups and the schedule

```sh
uv run treeeeeeeeeeeello backups create             # store + attachment files → data/backups/<time>
uv run treeeeeeeeeeeello backups list               # when, size, schema, attachments, scheduled or manual
uv run treeeeeeeeeeeello backups verify             # every backup, or name some; exit 1 if one is bad
uv run treeeeeeeeeeeello backups prune --keep 7     # old scheduled ones; shows them and asks first
uv run treeeeeeeeeeeello backups restore 2026-05-01T120000Z
uv run treeeeeeeeeeeello backups schedule           # last and next sync and backup, last failure
uv run treeeeeeeeeeeello backup some/dir            # a plain copy, usable with --data-dir
```

The web server can sync and back up by itself while it runs. This is off until
you add a section to `workspaces.config.toml` (leave a line out to turn that part
off) and restart the server:

```toml
[schedule]
sync_every_hours = 6
backup_every_hours = 24
backup_keep = 7
```

What is due comes from what is recorded (the last good sync of every workspace,
the newest full backup), so restarting the server neither skips nor repeats a
run, and a sync or backup made by hand counts. A failed run is shown in the top
bar and on `/backups`, and is tried again after 5 minutes, then 10, 20, and so
on. A read-only server runs nothing.

- **Making.** A backup is copied under a temporary name, checked, and only then
  given its name, so what you see listed is complete.
- **Pruning** deletes only scheduled backups beyond `backup_keep`: never one you
  made or renamed, and never the newest good one.
- **Restoring** happens in the terminal, with the web server stopped (`/backups`
  shows the exact commands). It refuses a bad backup, and a store that a server,
  a sync or any other program is using. It backs up the current store first,
  puts back the attachment files without deleting others, checks the result, and
  puts the original back if anything fails. To undo a restore, restore the
  `before-restore` backup it names.

## Disk space

```sh
uv run treeeeeeeeeeeello storage size            # every table, index and folder (--json, --all)
uv run treeeeeeeeeeeello storage compact --dry-run   # what compressing recorded model calls would save
uv run treeeeeeeeeeeello storage compact         # do it, beside a running server if you like
uv run treeeeeeeeeeeello storage vacuum          # give the freed space back to the disk
```

Most of a large store is recorded model calls: responses full of vectors, written
out as text. New ones are recorded compressed. `storage compact` compresses older
ones in place, which more than halves them. Nothing is lost: each body is
decompressed and compared with the original before it is replaced, and the
database refuses any update that changes more than how a body is stored. You can
interrupt it; the next run does the rest.

Compacting frees space _inside_ the store file, where new data reuses it.
`storage vacuum` rewrites the file without it. It needs free disk for two
temporary copies, and refuses while a web server or a sync uses the store.

In your own SQL, read these columns through `body_text()`, e.g.
`sql "SELECT id FROM model_calls WHERE body_text(request_body) LIKE '%travel%'"`.

The same breakdown is on **`/storage`** (linked from `/ops`), with a button to
compact.

## Capacity

```sh
uv run treeeeeeeeeeeello --data-dir data/repro loadtest --users 200 --seconds 20 --write-every 10
```

This simulates people on one board (live socket and HTTP) and reports latency
percentiles, message rates and the server's CPU and memory. By default it
starts its own managed server and stops it afterwards. `--write-every` moves
cards, so point `--data-dir` at a copy; it refuses to write to the store your
config names. On one laptop, 200 people see p95 22 ms board pages and changes from
others within 27 ms (details and limits in [docs/LIVE.md](LIVE.md)).
`/debug/threads` shows what every server thread is doing right now.

## When something is wrong

| You see                                          | Do                                                                                     |
| ------------------------------------------------ | -------------------------------------------------------------------------------------- |
| `API_KEY is not set`                             | follow Setup in the [README](../README.md#setup)                                       |
| `another sync is running`                        | wait, or see it with `status`; the lock goes away with its process                     |
| `port … is already in use`                       | `procs list`; the message names the process. Pick another with `--port`                |
| `store schema is v…, this version needs v…`      | run `status` once, then start `--read-only` again                                      |
| a model `not started, it needs about … GB`       | close something big, or lower `memory_reserve_gb`; `procs memory` shows who holds what |
| a job failed                                     | `/jobs` or `jobs show ID` has every step and the traceback                              |
| `error 1a2b3c4d` in the browser                  | look for that id in `data/logs/server.log`                                             |
| local edits disagree with the op log             | `local repair`                                                                         |
| the store itself is damaged                      | stop the server, `backups list`, `backups restore NAME`                                |
| a synthetic board looks out of date              | open it, or `synth build NAME`; `/runs` shows what each rule did                       |
