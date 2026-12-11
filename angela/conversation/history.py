"""The owner's conversation with Angela: one history across every surface."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from angela.domain import StoredMessage
from angela.infra.clock import iso, parse, utcnow
from angela.infra.db import Database


@dataclass(frozen=True, slots=True)
class Row:
    id: int
    message: StoredMessage
    turn_id: str | None


def _row(r) -> Row:
    return Row(int(r["id"]), StoredMessage(r["role"], r["text"], r["platform"], parse(r["at"])), r["turn_id"])


class History:
    def __init__(self, db: Database) -> None:
        self.db = db

    def append(self, role: str, text: str, platform: str, *, turn_id: str | None = None,
               at: datetime | None = None) -> int:
        cursor = self.db.execute(
            "INSERT INTO messages (role, text, platform, at, turn_id) VALUES (?, ?, ?, ?, ?)",
            (role, text, platform, iso(at or utcnow()), turn_id),
        )
        return int(cursor.lastrowid)

    def floor(self) -> int:
        """Messages at or below this id were cleared from the conversation by /clear."""
        start = self.db.one("SELECT message_id FROM context_start WHERE id = 1")
        return int(start["message_id"]) if start else 0

    def rows(self, after: int, before: int | None = None) -> list[Row]:
        """Every message with after < id < before, oldest first."""
        rows = self.db.all(
            "SELECT id, role, text, platform, at, turn_id FROM messages WHERE id > ? AND id < ? ORDER BY id",
            (after, before if before is not None else 2**62),
        )
        return [_row(r) for r in rows]

    def message(self, message_id: int) -> Row | None:
        row = self.db.one("SELECT id, role, text, platform, at, turn_id FROM messages WHERE id = ?", (message_id,))
        return _row(row) if row else None

    def rows_before(self, before: int, limit: int) -> list:
        """The last ``limit`` messages before a message id, within the current conversation."""
        rows = self.db.all(
            "SELECT id, role, text, platform, at, turn_id FROM messages WHERE id > ? AND id < ? ORDER BY id DESC LIMIT ?",
            (self.floor(), before, limit),
        )
        return [_row(r).message for r in reversed(rows)]

    def sent(self, turn_id: str, text: str | None = None) -> bool:
        return self.db.one("SELECT 1 FROM messages WHERE turn_id = ? AND role = 'assistant' AND (? IS NULL OR text = ?)",
                           (turn_id, text, text)) is not None

    def owner_message_id(self, turn_id: str) -> int | None:
        row = self.db.one("SELECT id FROM messages WHERE turn_id = ? AND role = 'user' ORDER BY id LIMIT 1",
                          (turn_id,))
        return int(row["id"]) if row else None

    def recent(self, limit: int, *, after: int = 0) -> list[StoredMessage]:
        rows = self.db.all(
            "SELECT id, role, text, platform, at, turn_id FROM messages WHERE id > ? ORDER BY id DESC LIMIT ?",
            (max(after, self.floor()), limit),
        )
        return [_row(r).message for r in reversed(rows)]

    def search(self, terms: list[str], limit: int = 10) -> list[Row]:
        """Messages containing every term, newest first, across the whole history (cleared parts too)."""
        terms = [term for term in terms if term.strip()][:5]
        if not terms:
            return []
        where = " AND ".join("text LIKE ? ESCAPE '\\'" for _ in terms)
        values = [f"%{_escape(term.strip())}%" for term in terms]
        rows = self.db.all(
            f"SELECT id, role, text, platform, at, turn_id FROM messages WHERE {where} ORDER BY id DESC LIMIT ?",
            (*values, limit),
        )
        return [_row(r) for r in rows]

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
        return self.db.one("SELECT 1 FROM seen_events WHERE platform = ? AND event_id = ?",
                           (platform, event_id)) is not None

    def accept(self, platform: str, events: tuple[str, ...]) -> None:
        for event in events:
            self.db.execute("INSERT INTO seen_events (platform, event_id, at) VALUES (?, ?, ?)",
                            (platform, event, iso(utcnow())))


def _escape(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
