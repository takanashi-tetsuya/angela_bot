CREATE TABLE tasks_v6 (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('reminder', 'research', 'text', 'public_search', 'weather', 'reflection', 'glance')),
    text TEXT NOT NULL,
    next_run_at TEXT NOT NULL,
    interval_seconds INTEGER,
    created_by TEXT NOT NULL CHECK (created_by IN ('owner', 'angela', 'system')),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'running', 'waiting', 'paused', 'completed', 'failed', 'cancelled')),
    attempts INTEGER NOT NULL DEFAULT 0,
    -- When the current occurrence first came due; retries stop a day after it.
    due_at TEXT,
    -- The composed message, kept while delivery is retried so the work is not redone.
    draft TEXT NOT NULL DEFAULT '',
    last_result TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    -- 0 while a failed task still has to be mentioned to the owner.
    reported INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT
);
INSERT INTO tasks_v6 SELECT * FROM tasks;
DROP TABLE tasks;
ALTER TABLE tasks_v6 RENAME TO tasks;
ALTER TABLE tasks ADD COLUMN checkpoint TEXT NOT NULL DEFAULT '';
ALTER TABLE tasks ADD COLUMN runs INTEGER NOT NULL DEFAULT 0;
CREATE INDEX tasks_due ON tasks (status, next_run_at);
CREATE INDEX messages_turn ON messages (turn_id) WHERE turn_id IS NOT NULL;
