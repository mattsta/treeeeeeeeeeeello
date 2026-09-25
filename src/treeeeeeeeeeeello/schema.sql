-- treeeeeeeeeeeello local store.
--
-- Three layers (see docs/ARCHITECTURE.md):
--   1. Ledger (append-only): sync_runs, api_calls, object_versions.
--      Nothing here is ever UPDATEd or DELETEd except sync_runs finishing.
--   2. Current state (derived): workspaces, boards, lists, cards, ... Rebuilt
--      from object_versions by `treeeeeeeeeeeello rebuild` at any time.
--   3. Sync cursors: sync_state, which tracks where incremental syncs resume.
--
-- Every current-state row keeps the full Trello JSON in `raw`, so fields we
-- don't promote to columns are still queryable with json_extract().

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- ---------------------------------------------------------------- ledger ---

CREATE TABLE IF NOT EXISTS sync_runs (
    id              INTEGER PRIMARY KEY,
    workspace       TEXT NOT NULL,
    mode            TEXT NOT NULL CHECK (mode IN ('incremental', 'full')),
    started_at      TEXT NOT NULL,
    finished_at     TEXT,
    status          TEXT NOT NULL DEFAULT 'running'
                    CHECK (status IN ('running', 'ok', 'failed')),
    error           TEXT,
    requests        INTEGER NOT NULL DEFAULT 0,
    boards_seen     INTEGER NOT NULL DEFAULT 0,
    boards_fetched  INTEGER NOT NULL DEFAULT 0,
    versions_added  INTEGER NOT NULL DEFAULT 0,
    tombstones      INTEGER NOT NULL DEFAULT 0,
    actions_added   INTEGER NOT NULL DEFAULT 0,
    rate_wait_s     REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS api_calls (
    id              INTEGER PRIMARY KEY,
    sync_run_id     INTEGER REFERENCES sync_runs(id),
    at              TEXT NOT NULL,
    method          TEXT NOT NULL,
    path            TEXT NOT NULL,
    params          TEXT NOT NULL,            -- JSON; never contains credentials
    status          INTEGER NOT NULL,
    attempt         INTEGER NOT NULL,
    duration_ms     REAL NOT NULL,
    response_bytes  INTEGER NOT NULL,
    token_remaining INTEGER,
    key_remaining   INTEGER
);
CREATE INDEX IF NOT EXISTS api_calls_run ON api_calls(sync_run_id);

-- One row per distinct observed state of any Trello object. A new row is
-- written only when the content hash changes, or when the object disappears
-- (deleted = 1, a tombstone). Full history of every object lives here.
CREATE TABLE IF NOT EXISTS object_versions (
    seq          INTEGER PRIMARY KEY,         -- global, monotonic
    kind         TEXT NOT NULL,               -- workspace|board|list|card|label|member|
                                              -- checklist|custom_field|action
    id           TEXT NOT NULL,               -- Trello id
    board_id     TEXT,
    sync_run_id  INTEGER NOT NULL REFERENCES sync_runs(id),
    observed_at  TEXT NOT NULL,
    deleted      INTEGER NOT NULL DEFAULT 0,
    content_hash TEXT NOT NULL,
    raw          TEXT NOT NULL                -- JSON as returned by Trello
);
CREATE INDEX IF NOT EXISTS object_versions_obj ON object_versions(kind, id, seq);
CREATE INDEX IF NOT EXISTS object_versions_board ON object_versions(board_id, kind);

CREATE TRIGGER IF NOT EXISTS object_versions_no_update
BEFORE UPDATE ON object_versions
BEGIN SELECT RAISE(ABORT, 'object_versions is append-only'); END;

CREATE TRIGGER IF NOT EXISTS object_versions_no_delete
BEFORE DELETE ON object_versions
BEGIN SELECT RAISE(ABORT, 'object_versions is append-only'); END;

-- Attachment files downloaded to data/attachments/. Ledger, not derived state,
-- so `rebuild` never forgets what is already on disk.
CREATE TABLE IF NOT EXISTS attachment_files (
    attachment_id  TEXT PRIMARY KEY,
    card_id        TEXT NOT NULL,
    local_path     TEXT NOT NULL,      -- relative to the data dir
    bytes          INTEGER NOT NULL,
    sha256         TEXT NOT NULL,
    downloaded_at  TEXT NOT NULL,
    sync_run_id    INTEGER REFERENCES sync_runs(id)
);

-- Failed download attempts (append-only). A file with errors but no
-- attachment_files row is retried on every sync until it succeeds.
CREATE TABLE IF NOT EXISTS attachment_errors (
    id             INTEGER PRIMARY KEY,
    attachment_id  TEXT NOT NULL,
    card_id        TEXT NOT NULL,
    at             TEXT NOT NULL,
    sync_run_id    INTEGER REFERENCES sync_runs(id),
    error          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS attachment_errors_att ON attachment_errors(attachment_id);

-- Latest version pointer per object (fast "has this changed?" checks).
CREATE TABLE IF NOT EXISTS object_heads (
    kind         TEXT NOT NULL,
    id           TEXT NOT NULL,
    board_id     TEXT,
    seq          INTEGER NOT NULL REFERENCES object_versions(seq),
    content_hash TEXT NOT NULL,
    deleted      INTEGER NOT NULL,
    PRIMARY KEY (kind, id)
);

-- ---------------------------------------------------------- sync cursors ---

CREATE TABLE IF NOT EXISTS sync_state (
    board_id              TEXT PRIMARY KEY,
    workspace             TEXT NOT NULL,
    date_last_activity    TEXT,      -- board.dateLastActivity at last fetch
    last_action_id        TEXT,      -- newest action id ingested
    last_fetched_at       TEXT,
    last_full_sync_at     TEXT
);

-- --------------------------------------------------------- current state ---

CREATE TABLE IF NOT EXISTS workspaces (
    id           TEXT PRIMARY KEY,
    name         TEXT,               -- short name (url slug)
    display_name TEXT,
    url          TEXT,
    raw          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS boards (
    id                 TEXT PRIMARY KEY,
    workspace_id       TEXT,
    name               TEXT NOT NULL,
    description        TEXT,
    closed             INTEGER NOT NULL,
    url                TEXT,
    short_link         TEXT,
    date_last_activity TEXT,
    deleted            INTEGER NOT NULL DEFAULT 0,
    raw                TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS lists (
    id        TEXT PRIMARY KEY,
    board_id  TEXT NOT NULL,
    name      TEXT NOT NULL,
    closed    INTEGER NOT NULL,
    pos       REAL,
    deleted   INTEGER NOT NULL DEFAULT 0,
    raw       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS lists_board ON lists(board_id, pos);

CREATE TABLE IF NOT EXISTS cards (
    id                  TEXT PRIMARY KEY,
    board_id            TEXT NOT NULL,
    list_id             TEXT,
    name                TEXT NOT NULL,
    description         TEXT,
    closed              INTEGER NOT NULL,
    pos                 REAL,
    due                 TEXT,
    due_complete        INTEGER,
    start               TEXT,
    url                 TEXT,
    short_link          TEXT,
    id_short            INTEGER,
    date_last_activity  TEXT,
    created_at          TEXT,   -- derived from the Trello object id timestamp
    deleted             INTEGER NOT NULL DEFAULT 0,
    raw                 TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS cards_list ON cards(list_id, pos);
CREATE INDEX IF NOT EXISTS cards_board ON cards(board_id);

CREATE TABLE IF NOT EXISTS labels (
    id        TEXT PRIMARY KEY,
    board_id  TEXT NOT NULL,
    name      TEXT,
    color     TEXT,
    deleted   INTEGER NOT NULL DEFAULT 0,
    raw       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS card_labels (
    card_id  TEXT NOT NULL,
    label_id TEXT NOT NULL,
    PRIMARY KEY (card_id, label_id)
);

CREATE TABLE IF NOT EXISTS members (
    id         TEXT PRIMARY KEY,
    username   TEXT,
    full_name  TEXT,
    raw        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS board_members (
    board_id    TEXT NOT NULL,
    member_id   TEXT NOT NULL,
    member_type TEXT,
    PRIMARY KEY (board_id, member_id)
);

CREATE TABLE IF NOT EXISTS card_members (
    card_id   TEXT NOT NULL,
    member_id TEXT NOT NULL,
    PRIMARY KEY (card_id, member_id)
);

CREATE TABLE IF NOT EXISTS checklists (
    id        TEXT PRIMARY KEY,
    board_id  TEXT NOT NULL,
    card_id   TEXT NOT NULL,
    name      TEXT,
    pos       REAL,
    deleted   INTEGER NOT NULL DEFAULT 0,
    raw       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS checklists_card ON checklists(card_id, pos);

CREATE TABLE IF NOT EXISTS check_items (
    id            TEXT PRIMARY KEY,
    checklist_id  TEXT NOT NULL,
    card_id       TEXT NOT NULL,
    name          TEXT,
    state         TEXT,               -- complete | incomplete
    pos           REAL,
    due           TEXT,
    member_id     TEXT,
    raw           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS check_items_checklist ON check_items(checklist_id, pos);
CREATE INDEX IF NOT EXISTS check_items_card ON check_items(card_id);

CREATE TABLE IF NOT EXISTS custom_fields (
    id        TEXT PRIMARY KEY,
    board_id  TEXT NOT NULL,
    name      TEXT,
    type      TEXT,
    deleted   INTEGER NOT NULL DEFAULT 0,
    raw       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS custom_field_items (
    id               TEXT PRIMARY KEY,
    card_id          TEXT NOT NULL,
    custom_field_id  TEXT NOT NULL,
    value_text       TEXT,            -- text/number/date/checked flattened to text
    option_id        TEXT,            -- for list-type fields
    raw              TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS custom_field_items_card ON custom_field_items(card_id);

CREATE TABLE IF NOT EXISTS attachments (
    id         TEXT PRIMARY KEY,
    card_id    TEXT NOT NULL,
    name       TEXT,
    url        TEXT,
    mime_type  TEXT,
    bytes      INTEGER,
    is_upload  INTEGER,
    date       TEXT,
    raw        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS attachments_card ON attachments(card_id);

-- Actions are Trello's event log: comments, moves, edits, creations, etc.
-- They are immutable except comment text edits (updateComment actions).
CREATE TABLE IF NOT EXISTS actions (
    id          TEXT PRIMARY KEY,
    board_id    TEXT,
    card_id     TEXT,
    list_id     TEXT,
    type        TEXT NOT NULL,
    date        TEXT NOT NULL,
    member_id   TEXT,
    text        TEXT,                 -- comment body for commentCard
    raw         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS actions_card ON actions(card_id, date);
CREATE INDEX IF NOT EXISTS actions_board ON actions(board_id, date);
CREATE INDEX IF NOT EXISTS actions_type ON actions(type);

-- Convenience view: comments on cards, oldest first per card.
CREATE VIEW IF NOT EXISTS comments AS
    SELECT a.id, a.card_id, a.board_id, a.date, a.member_id,
           m.username, m.full_name, a.text
    FROM actions a LEFT JOIN members m ON m.id = a.member_id
    WHERE a.type = 'commentCard';

-- Convenience view: cards with their list and board names and status.
CREATE VIEW IF NOT EXISTS card_overview AS
    SELECT c.id, c.id_short, b.name AS board, l.name AS list, c.name,
           c.closed, c.due, c.due_complete, c.date_last_activity, c.url,
           (SELECT group_concat(COALESCE(lb.name, lb.color), ', ')
              FROM card_labels cl JOIN labels lb ON lb.id = cl.label_id
             WHERE cl.card_id = c.id) AS labels,
           (SELECT count(*) FROM check_items ci WHERE ci.card_id = c.id) AS check_total,
           (SELECT count(*) FROM check_items ci
             WHERE ci.card_id = c.id AND ci.state = 'complete') AS check_done,
           (SELECT count(*) FROM comments cm WHERE cm.card_id = c.id) AS comment_count,
           (SELECT count(*) FROM attachments at WHERE at.card_id = c.id) AS attachment_count
    FROM cards c
    JOIN boards b ON b.id = c.board_id
    LEFT JOIN lists l ON l.id = c.list_id
    WHERE c.deleted = 0;
