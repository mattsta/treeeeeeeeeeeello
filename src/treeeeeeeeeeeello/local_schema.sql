-- Local edit layer. Sits beside the Trello mirror in the same database and is
-- never touched by sync or `rebuild`; the mirror is never touched by this.
--
--   local_ops      append-only log of every local edit (the source of truth)
--   local_patches  derived: per-object field overrides, refolded from ops
--   eff_*          views: mirror state with local patches applied
--
-- An op carries `base`: the mirror's values for the fields it changed, as they
-- were when the edit was made. Comparing base to the current mirror shows when
-- Trello moved underneath a local edit.

CREATE TABLE IF NOT EXISTS local_ops (
    id         INTEGER PRIMARY KEY,
    at         TEXT NOT NULL,
    actor      TEXT NOT NULL,
    op         TEXT NOT NULL,      -- create_card | update | note | revert
    kind       TEXT NOT NULL,      -- card | check_item | op
    target_id  TEXT NOT NULL,
    board_id   TEXT,
    payload    TEXT NOT NULL,      -- JSON: fields set, note text, or reverted op id
    base       TEXT NOT NULL,      -- JSON: mirror values of those fields at edit time
    session    TEXT                -- the web page (live client id) that made the edit, if any
);
CREATE INDEX IF NOT EXISTS local_ops_target ON local_ops(kind, target_id);

CREATE TRIGGER IF NOT EXISTS local_ops_no_update
BEFORE UPDATE ON local_ops
BEGIN SELECT RAISE(ABORT, 'local_ops is append-only'); END;

CREATE TRIGGER IF NOT EXISTS local_ops_no_delete
BEFORE DELETE ON local_ops
BEGIN SELECT RAISE(ABORT, 'local_ops is append-only'); END;

CREATE TABLE IF NOT EXISTS local_patches (
    kind       TEXT NOT NULL,
    id         TEXT NOT NULL,
    board_id   TEXT,
    patch      TEXT NOT NULL,      -- JSON object of overridden fields
    is_new     INTEGER NOT NULL,   -- 1 = exists only locally
    last_op_id INTEGER NOT NULL,
    PRIMARY KEY (kind, id)
);

-- `local_modified`: the local value differs from Trello's (an edit undone by hand does not).
-- `closed` is the card's own archived flag (what Archive/Unarchive toggles).
-- A card in an archived list is hidden in Trello too, and nothing on a closed board
-- can be reached at all. So:
--   is_open        live: the card, its list and its board are all open. Filter on
--                  this, not on `closed`, when you mean live cards
--   board_closed   its board is closed or gone: neither open nor archived
--   open_on_board  open as far as card and list go, whatever the board's state
DROP VIEW IF EXISTS eff_cards;
CREATE VIEW eff_cards AS
    SELECT u.*, COALESCE(l.closed, 0) AS list_closed,
           (COALESCE(b.closed, 0) = 1 OR COALESCE(b.deleted, 0) = 1) AS board_closed,
           (u.closed = 0 AND COALESCE(l.closed, 0) = 0) AS open_on_board,
           (u.closed = 0 AND COALESCE(l.closed, 0) = 0
            AND COALESCE(b.closed, 0) = 0 AND COALESCE(b.deleted, 0) = 0) AS is_open
    FROM (
    SELECT c.id, c.board_id,
           COALESCE(json_extract(p.patch, '$.list_id'), c.list_id)         AS list_id,
           COALESCE(json_extract(p.patch, '$.name'), c.name)               AS name,
           COALESCE(json_extract(p.patch, '$.description'), c.description) AS description,
           COALESCE(json_extract(p.patch, '$.closed'), c.closed)           AS closed,
           COALESCE(json_extract(p.patch, '$.pos'), c.pos)                 AS pos,
           c.due, c.due_complete, c.short_link, c.url, c.date_last_activity,
           (p.patch IS NOT NULL AND (
               COALESCE(json_extract(p.patch, '$.list_id'), c.list_id) IS NOT c.list_id
               OR COALESCE(json_extract(p.patch, '$.name'), c.name) IS NOT c.name
               OR COALESCE(json_extract(p.patch, '$.description'), c.description) IS NOT c.description
               OR COALESCE(json_extract(p.patch, '$.closed'), c.closed) IS NOT c.closed
               OR COALESCE(json_extract(p.patch, '$.pos'), c.pos) IS NOT c.pos)) AS local_modified,
           0 AS local_new
    FROM cards c LEFT JOIN local_patches p ON p.kind = 'card' AND p.id = c.id
    WHERE c.deleted = 0
    UNION ALL
    SELECT p.id, p.board_id,
           json_extract(p.patch, '$.list_id'), json_extract(p.patch, '$.name'),
           json_extract(p.patch, '$.description'), COALESCE(json_extract(p.patch, '$.closed'), 0),
           json_extract(p.patch, '$.pos'),
           NULL, 0, NULL, NULL, NULL,
           1, 1
    FROM local_patches p WHERE p.kind = 'card' AND p.is_new = 1
    ) u LEFT JOIN lists l ON l.id = u.list_id LEFT JOIN boards b ON b.id = u.board_id;

DROP VIEW IF EXISTS eff_check_items;
CREATE VIEW eff_check_items AS
    SELECT i.id, i.checklist_id, i.card_id, i.name, i.pos,
           COALESCE(json_extract(p.patch, '$.state'), i.state) AS state,
           (p.patch IS NOT NULL
               AND COALESCE(json_extract(p.patch, '$.state'), i.state) IS NOT i.state) AS local_modified
    FROM check_items i LEFT JOIN local_patches p ON p.kind = 'check_item' AND p.id = i.id;

-- Patched objects that still differ from Trello: what "changed locally" counts.
DROP VIEW IF EXISTS local_changes;
CREATE VIEW local_changes AS
    SELECT p.kind, p.id, p.board_id FROM local_patches p
    WHERE (p.kind = 'card' AND EXISTS (
               SELECT 1 FROM eff_cards e WHERE e.id = p.id AND e.local_modified))
       OR (p.kind = 'check_item' AND EXISTS (
               SELECT 1 FROM eff_check_items i WHERE i.id = p.id AND i.local_modified));
