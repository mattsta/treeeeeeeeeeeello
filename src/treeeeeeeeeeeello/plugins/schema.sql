-- Plugin & synthetic workspace layer. Reads ground truth (mirror + local ops)
-- through the eff_* views; writes only here. Every table is append-only:
-- results are never updated, a re-run or rebuild adds new rows.
--
-- Provenance: each plugin run and synthetic build records the input snapshot
-- it saw, input_seq = max(object_versions.seq) and input_op = max(local_ops.id),
-- so any result can be traced to (and reproduced against) exact inputs.

CREATE TABLE IF NOT EXISTS plugin_runs (
    id           INTEGER PRIMARY KEY,
    plugin       TEXT NOT NULL,
    version      TEXT NOT NULL,
    kind         TEXT NOT NULL,              -- selector | scorer
    params       TEXT NOT NULL,              -- JSON, canonical
    params_hash  TEXT NOT NULL,
    input_seq    INTEGER,
    input_op     INTEGER,
    scope        TEXT NOT NULL,              -- JSON: board ids / status the run covered
    build_id     INTEGER,                    -- set when run as part of a synthetic build
    started_at   TEXT NOT NULL,
    finished_at  TEXT,
    status       TEXT NOT NULL CHECK (status IN ('running', 'ok', 'failed')),
    error        TEXT,
    cards_in     INTEGER,
    rows_out     INTEGER
);

-- One row per card a plugin produced output for. For selectors value is 1
-- (selected); for scorers the score. `reason` is human-readable provenance.
CREATE TABLE IF NOT EXISTS plugin_results (
    run_id   INTEGER NOT NULL REFERENCES plugin_runs(id),
    card_id  TEXT NOT NULL,
    value    REAL NOT NULL,
    reason   TEXT NOT NULL,
    detail   TEXT,                           -- JSON: per-component breakdown
    PRIMARY KEY (run_id, card_id)
);

-- Synthetic workspace definitions (TOML). A redefinition appends a version;
-- the latest per name is current.
CREATE TABLE IF NOT EXISTS synthetic_definitions (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    toml        TEXT NOT NULL,
    toml_hash   TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS synthetic_definitions_name ON synthetic_definitions(name, id);

CREATE TABLE IF NOT EXISTS synthetic_builds (
    id             INTEGER PRIMARY KEY,
    definition_id  INTEGER NOT NULL REFERENCES synthetic_definitions(id),
    name           TEXT NOT NULL,
    built_at       TEXT NOT NULL,
    input_seq      INTEGER,
    input_op       INTEGER,
    cards_in       INTEGER NOT NULL,
    cards_placed   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS synthetic_builds_name ON synthetic_builds(name, id);

CREATE TABLE IF NOT EXISTS synthetic_placements (
    build_id   INTEGER NOT NULL REFERENCES synthetic_builds(id),
    list_name  TEXT NOT NULL,
    list_pos   INTEGER NOT NULL,
    card_id    TEXT NOT NULL,
    pos        INTEGER NOT NULL,
    score      REAL,
    reason     TEXT NOT NULL,
    PRIMARY KEY (build_id, card_id)
);

CREATE TRIGGER IF NOT EXISTS plugin_results_no_update BEFORE UPDATE ON plugin_results
BEGIN SELECT RAISE(ABORT, 'plugin_results is append-only'); END;
CREATE TRIGGER IF NOT EXISTS plugin_results_no_delete BEFORE DELETE ON plugin_results
BEGIN SELECT RAISE(ABORT, 'plugin_results is append-only'); END;
CREATE TRIGGER IF NOT EXISTS synthetic_placements_no_update BEFORE UPDATE ON synthetic_placements
BEGIN SELECT RAISE(ABORT, 'synthetic_placements is append-only'); END;
CREATE TRIGGER IF NOT EXISTS synthetic_placements_no_delete BEFORE DELETE ON synthetic_placements
BEGIN SELECT RAISE(ABORT, 'synthetic_placements is append-only'); END;
CREATE TRIGGER IF NOT EXISTS synthetic_definitions_no_update BEFORE UPDATE ON synthetic_definitions
BEGIN SELECT RAISE(ABORT, 'synthetic_definitions is append-only'); END;
