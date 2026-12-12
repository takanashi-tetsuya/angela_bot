"""Working notes: short, always-visible notes about the owner and ongoing matters.

Unlike Mem0 memories, which are searched, every active note is placed in every
prompt (newest first, within a token budget). Each note says whether the owner
said it or Angela inferred it, and every change is kept as a version.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from angela.infra import clock
from angela.infra.db import Database
from angela.llm.tokens import estimate_text

SOURCES = ("owner", "inferred")
MAX_CHARS = 500


@dataclass(frozen=True, slots=True)
class Note:
    id: int
    text: str
    source: str
    updated_at: datetime

    def line(self) -> str:
        label = "owner said" if self.source == "owner" else "inferred"
        return f"#{self.id} [{label}] {self.text}"


def _note(row) -> Note:
    return Note(row["id"], row["text"], row["source"], clock.parse(row["updated_at"]))


class NotesStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    def add(self, text: str, source: str, *, by: str) -> Note:
        text = _clean(text)
        if source not in SOURCES:
            raise ValueError(f"source must be one of {SOURCES}")
        now = clock.iso(clock.utcnow())
        cursor = self.db.execute("INSERT INTO notes (text, source, created_at, updated_at) VALUES (?, ?, ?, ?)",
                                 (text, source, now, now))
        self._version(int(cursor.lastrowid), text, source, "added", by, now)
        return self.note(int(cursor.lastrowid))

    def revise(self, note_id: int, text: str, source: str | None = None, *, by: str) -> Note:
        current = self.note(note_id)
        text = _clean(text)
        source = source or current.source
        if source not in SOURCES:
            raise ValueError(f"source must be one of {SOURCES}")
        now = clock.iso(clock.utcnow())
        self.db.execute("UPDATE notes SET text = ?, source = ?, updated_at = ? WHERE id = ?",
                        (text, source, now, note_id))
        self._version(note_id, text, source, "revised", by, now)
        return self.note(note_id)

    def delete(self, note_id: int, *, by: str) -> bool:
        try:
            current = self.note(note_id)
        except KeyError:
            return False
        now = clock.iso(clock.utcnow())
        self.db.execute("UPDATE notes SET active = 0, updated_at = ? WHERE id = ?", (now, note_id))
        self._version(note_id, current.text, current.source, "deleted", by, now)
        return True

    def note(self, note_id: int) -> Note:
        row = self.db.one("SELECT * FROM notes WHERE id = ? AND active = 1", (note_id,))
        if row is None:
            raise KeyError(note_id)
        return _note(row)

    def active(self) -> list[Note]:
        return [_note(row) for row in self.db.all("SELECT * FROM notes WHERE active = 1 ORDER BY updated_at DESC, id DESC")]

    def versions(self, note_id: int) -> list[tuple[str, str, str, str]]:
        rows = self.db.all("SELECT change, by, text, at FROM note_versions WHERE note_id = ? ORDER BY id", (note_id,))
        return [(row["change"], row["by"], row["text"], row["at"]) for row in rows]

    def for_prompt(self, budget_tokens: int) -> tuple[list[str], int]:
        """Lines for the prompt, newest first, within the budget, and how many notes did not fit."""
        lines: list[str] = []
        used = 0
        notes = self.active()
        for note in notes:
            line = note.line()
            cost = estimate_text(line) + 2
            if used + cost > budget_tokens:
                break
            lines.append(line)
            used += cost
        return lines, len(notes) - len(lines)

    def _version(self, note_id: int, text: str, source: str, change: str, by: str, at: str) -> None:
        self.db.execute("INSERT INTO note_versions (note_id, text, source, change, by, at) VALUES (?, ?, ?, ?, ?, ?)",
                        (note_id, text, source, change, by, at))


def _clean(text: str) -> str:
    text = " ".join(str(text).split())
    if not text:
        raise ValueError("a note needs text")
    if len(text) > MAX_CHARS:
        raise ValueError(f"keep a note under {MAX_CHARS} characters")
    return text
