-- Working notes shown to the model on every turn, with every revision kept.
CREATE TABLE notes (
    id INTEGER PRIMARY KEY,
    text TEXT NOT NULL,
    -- owner: the owner's own words; inferred: Angela's guess.
    source TEXT NOT NULL CHECK (source IN ('owner', 'inferred')),
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE note_versions (
    id INTEGER PRIMARY KEY,
    note_id INTEGER NOT NULL REFERENCES notes (id),
    text TEXT NOT NULL,
    source TEXT NOT NULL,
    change TEXT NOT NULL CHECK (change IN ('added', 'revised', 'deleted')),
    by TEXT NOT NULL CHECK (by IN ('owner', 'angela')),
    at TEXT NOT NULL
);

-- Long-term memory writes wait here until Mem0 has taken them, so none is lost on a crash.
CREATE TABLE memory_queue (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('owner_words', 'fact')),
    -- JSON: {"text", "platform", "at"} for owner_words; {"text", "source", "at"} for fact.
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'done', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    next_try_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    done_at TEXT
);
CREATE INDEX memory_queue_pending ON memory_queue (status, next_try_at);
