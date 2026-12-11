"""The owner's conversation with Angela: one history across every surface."""
from __future__ import annotations

from angela.domain import StoredMessage
from angela.infra.clock import iso, parse, utcnow
from angela.infra.db import Database


class History:
    def __init__(self, db: Database) -> None:
        self.db = db

    def append(self, role: str, text: str, platform: str) -> int:
        cursor = self.db.execute(
            "INSERT INTO messages (role, text, platform, at) VALUES (?, ?, ?, ?)",
            (role, text, platform, iso(utcnow())),
        )
        return int(cursor.lastrowid)

    def recent(self, limit: int) -> list[StoredMessage]:
        start = self.db.one("SELECT message_id FROM context_start WHERE id = 1")
        floor = int(start["message_id"]) if start else 0
        rows = self.db.all(
            "SELECT role, text, platform, at FROM messages WHERE id > ? ORDER BY id DESC LIMIT ?",
            (floor, limit),
        )
        return [StoredMessage(r["role"], r["text"], r["platform"], parse(r["at"])) for r in reversed(rows)]

    def since(self, message_id: int, limit: int = 200) -> list[StoredMessage]:
        rows = self.db.all(
            "SELECT role, text, platform, at FROM messages WHERE id > ? ORDER BY id LIMIT ?",
            (message_id, limit),
        )
        return [StoredMessage(r["role"], r["text"], r["platform"], parse(r["at"])) for r in rows]

    def last_id(self) -> int:
        row = self.db.one("SELECT MAX(id) AS id FROM messages")
        return int(row["id"] or 0) if row else 0

    def last_owner_message_at(self):
        row = self.db.one("SELECT at FROM messages WHERE role = 'user' ORDER BY id DESC LIMIT 1")
        return parse(row["at"]) if row else None

    def clear_context(self) -> None:
        self.db.execute(
            "INSERT INTO context_start (id, message_id) VALUES (1, ?) "
            "ON CONFLICT(id) DO UPDATE SET message_id = excluded.message_id",
            (self.last_id(),),
        )

    def seen(self, platform: str, event_id: str) -> bool:
        """Record an event; return True when it was already handled."""

        cursor = self.db.execute(
            "INSERT OR IGNORE INTO seen_events (platform, event_id, at) VALUES (?, ?, ?)",
            (platform, event_id, iso(utcnow())),
        )
        return cursor.rowcount == 0

    def forget_event(self, platform: str, event_id: str) -> None:
        self.db.execute("DELETE FROM seen_events WHERE platform = ? AND event_id = ?", (platform, event_id))
