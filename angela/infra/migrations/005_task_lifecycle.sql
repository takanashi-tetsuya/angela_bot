-- Tasks get an explicit state. A task is finished only once its message was delivered;
-- failed deliveries are retried with backoff for up to a day, then reported to the owner.
CREATE TABLE tasks_v5 (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('reminder', 'research', 'reflection', 'glance')),
    text TEXT NOT NULL,
    next_run_at TEXT NOT NULL,
    interval_seconds INTEGER,
    created_by TEXT NOT NULL CHECK (created_by IN ('owner', 'angela', 'system')),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'running', 'waiting', 'completed', 'failed', 'cancelled')),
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
INSERT INTO tasks_v5 (id, kind, text, next_run_at, interval_seconds, created_by, status, last_result, created_at)
SELECT id, kind, text, next_run_at, interval_seconds, created_by,
       CASE active WHEN 1 THEN 'pending' ELSE 'completed' END, last_result, created_at
FROM tasks;
DROP TABLE tasks;
ALTER TABLE tasks_v5 RENAME TO tasks;
CREATE INDEX tasks_due ON tasks (status, next_run_at);

-- Migrated records from the old Angela, so the import can run again without duplicates.
CREATE TABLE imported (
    source TEXT NOT NULL,
    source_id TEXT NOT NULL,
    target TEXT NOT NULL,
    at TEXT NOT NULL,
    PRIMARY KEY (source, source_id)
);
