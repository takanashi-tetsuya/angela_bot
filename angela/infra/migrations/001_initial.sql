-- Conversation history with the owner, across every surface.
CREATE TABLE messages (
    id INTEGER PRIMARY KEY,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    text TEXT NOT NULL,
    platform TEXT NOT NULL,
    at TEXT NOT NULL
);
-- /clear moves this marker; older messages stay for memory but leave the prompt.
CREATE TABLE context_start (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    message_id INTEGER NOT NULL
);

-- Platform events already handled, so retries are not answered twice.
CREATE TABLE seen_events (
    platform TEXT NOT NULL,
    event_id TEXT NOT NULL,
    at TEXT NOT NULL,
    PRIMARY KEY (platform, event_id)
);

-- Scheduled work: reminders, research and Angela's own reflection.
CREATE TABLE tasks (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('reminder', 'research', 'reflection')),
    text TEXT NOT NULL,
    next_run_at TEXT NOT NULL,
    interval_seconds INTEGER,
    created_by TEXT NOT NULL CHECK (created_by IN ('owner', 'angela', 'system')),
    active INTEGER NOT NULL DEFAULT 1,
    last_result TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

-- Angela's private thoughts from reflection.
CREATE TABLE thoughts (
    id INTEGER PRIMARY KEY,
    text TEXT NOT NULL,
    at TEXT NOT NULL
);

-- Messages Angela sent on her own, for the outreach limits.
CREATE TABLE outreach (
    id INTEGER PRIMARY KEY,
    text TEXT NOT NULL,
    at TEXT NOT NULL
);

-- Sandbox actions that wait for the owner's decision.
CREATE TABLE approvals (
    id TEXT PRIMARY KEY,
    tool TEXT NOT NULL,
    arguments TEXT NOT NULL,
    reason TEXT NOT NULL,
    review TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'denied', 'expired')),
    result TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    decided_at TEXT
);

-- Small key/value settings changed at runtime (/mind on|off).
CREATE TABLE settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
