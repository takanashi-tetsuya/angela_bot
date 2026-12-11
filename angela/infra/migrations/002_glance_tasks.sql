-- Screen perception adds a repeating system task, "glance". SQLite cannot change a
-- CHECK constraint in place, so the table is rebuilt with the wider list of kinds.
CREATE TABLE tasks_new (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('reminder', 'research', 'reflection', 'glance')),
    text TEXT NOT NULL,
    next_run_at TEXT NOT NULL,
    interval_seconds INTEGER,
    created_by TEXT NOT NULL CHECK (created_by IN ('owner', 'angela', 'system')),
    active INTEGER NOT NULL DEFAULT 1,
    last_result TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
INSERT INTO tasks_new SELECT id, kind, text, next_run_at, interval_seconds, created_by, active, last_result, created_at
    FROM tasks;
DROP TABLE tasks;
ALTER TABLE tasks_new RENAME TO tasks;
