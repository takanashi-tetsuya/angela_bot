"""SQLite tables for task state, execution receipts, wakeups and the operator's journal."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY, owner TEXT NOT NULL, goal TEXT NOT NULL,
    state TEXT NOT NULL, priority INTEGER NOT NULL, scope TEXT NOT NULL,
    run INTEGER NOT NULL DEFAULT 1, max_runs INTEGER NOT NULL,
    interval_seconds REAL, event_key TEXT, next_wake REAL, pending_event INTEGER NOT NULL DEFAULT 0,
    expires_at REAL NOT NULL, deadline_seconds REAL NOT NULL,
    seconds_used REAL NOT NULL DEFAULT 0,
    max_tokens INTEGER NOT NULL, tokens_used INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
    notification_interval REAL NOT NULL, last_notified REAL,
    created_at REAL NOT NULL, updated_at REAL NOT NULL,
    last_result TEXT, error TEXT, previous_state TEXT, use_model INTEGER NOT NULL DEFAULT 0, condition TEXT,
    remember_result INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS tasks_ready ON tasks(state, priority DESC, next_wake);
CREATE INDEX IF NOT EXISTS tasks_owner ON tasks(owner, created_at);
CREATE TABLE IF NOT EXISTS submissions (
    owner TEXT NOT NULL, request_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
    task_id TEXT NOT NULL UNIQUE REFERENCES tasks,
    PRIMARY KEY(owner,request_id)
);
CREATE TABLE IF NOT EXISTS task_dependencies (
    task_id TEXT NOT NULL REFERENCES tasks, prerequisite TEXT NOT NULL REFERENCES tasks,
    PRIMARY KEY(task_id, prerequisite)
);
CREATE TABLE IF NOT EXISTS steps (
    task_id TEXT NOT NULL REFERENCES tasks, id TEXT NOT NULL, ordinal INTEGER NOT NULL,
    role TEXT NOT NULL, goal TEXT NOT NULL, criteria TEXT NOT NULL,
    tool TEXT NOT NULL, arguments TEXT NOT NULL, depends_on TEXT NOT NULL,
    PRIMARY KEY(task_id, id)
);
CREATE TABLE IF NOT EXISTS executions (
    id TEXT PRIMARY KEY, task_id TEXT NOT NULL, step_id TEXT NOT NULL, run INTEGER NOT NULL,
    status TEXT NOT NULL, lease TEXT, started_at REAL, deadline_at REAL,
    preview TEXT, approved INTEGER, result TEXT, ended_at REAL, token_reservation INTEGER NOT NULL DEFAULT 0,
    UNIQUE(task_id, step_id, run),
    FOREIGN KEY(task_id, step_id) REFERENCES steps(task_id, id)
);
CREATE INDEX IF NOT EXISTS executions_task ON executions(task_id,run);
CREATE TABLE IF NOT EXISTS wakes (
    task_id TEXT NOT NULL REFERENCES tasks, event_id TEXT NOT NULL,
    PRIMARY KEY(task_id, event_id)
);
CREATE TABLE IF NOT EXISTS fences (
    task_id TEXT PRIMARY KEY REFERENCES tasks, action TEXT NOT NULL,
    version TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_outbox (
    task_id TEXT NOT NULL REFERENCES tasks, note_id TEXT NOT NULL,
    PRIMARY KEY(task_id,note_id)
);
CREATE TABLE IF NOT EXISTS journal (
    id INTEGER PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks,
    type TEXT NOT NULL, state TEXT NOT NULL, message TEXT NOT NULL,
    detail TEXT NOT NULL, created_at REAL NOT NULL, notify INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS journal_task ON journal(task_id,id);
"""
