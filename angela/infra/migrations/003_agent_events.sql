-- Every agent turn and each step inside it, so a turn can resume after a restart
-- or after background work gives way to the owner, without repeating finished actions.
CREATE TABLE turns (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('owner', 'background')),
    platform TEXT NOT NULL,
    -- JSON: what started the turn (the owner's text and message id, or the background instruction).
    request TEXT NOT NULL,
    task_id INTEGER,
    status TEXT NOT NULL CHECK (status IN ('running', 'completed', 'failed', 'interrupted', 'cancelled')),
    -- 0 while an interrupted turn still has to be mentioned to the owner.
    reported INTEGER NOT NULL DEFAULT 1,
    started_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX turns_open ON turns (status, kind);
CREATE INDEX turns_task ON turns (task_id);

CREATE TABLE events (
    id INTEGER PRIMARY KEY,
    turn_id TEXT NOT NULL REFERENCES turns (id),
    -- model: one assistant message; tool_start/tool_result: one tool call; final: the turn's answer.
    type TEXT NOT NULL CHECK (type IN ('model', 'tool_start', 'tool_result', 'final')),
    call_id TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL,
    at TEXT NOT NULL
);
CREATE INDEX events_turn ON events (turn_id, id);

-- Conversation messages point at the turn that produced them, so recent tool work can be shown again.
ALTER TABLE messages ADD COLUMN turn_id TEXT;

-- Older conversation folded into summaries once the context fills up. Raw messages stay searchable.
CREATE TABLE summaries (
    id INTEGER PRIMARY KEY,
    upto_message_id INTEGER NOT NULL,
    text TEXT NOT NULL,
    at TEXT NOT NULL
);
