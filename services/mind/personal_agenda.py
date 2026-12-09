"""A typed, read-only projection of existing personal task and reflection state.

The authoritative stores are not copied. This module adds no execution grant
and does not turn a reflection into a command or an externally completed task.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True, slots=True)
class AgendaEntry:
    id: str
    origin: Literal["owner", "self", "legacy"]
    state: str
    summary: str
    next_at: float | None = None
    runs: int | None = None
    kind: str | None = None


def _short(text, limit=120):
    return " ".join(str(text).split())[:limit]


def reflection_entry(note, store, *, include_local_notes=False):
    text = note.text if include_local_notes or (note.audience == "shareable" and store.remote_text_allowed(note.id)) else "[Private reflection]"
    return AgendaEntry("thought:" + note.id, "self", "open_review", _short(text),
                       note.revisit_at, kind=note.kind)


def local_entries(work, store=None, *, include_local_notes=False):
    """Read existing stores without creating or duplicating any task."""
    entries = [
        AgendaEntry("local:" + row["id"], row.get("origin", "owner"), row["status"],
                    _short(row["goal"]), float(row["next_at"]) if row["status"] == "active" else None,
                    row["runs"], row.get("kind", "research"))
        for row in work.list()
    ]
    if store is not None:
        for note in store.open_followup_records():
            # Never project a local-only notebook into a remote platform.
            entries.append(reflection_entry(note, store, include_local_notes=include_local_notes))
    return tuple(sorted(entries, key=lambda entry: (entry.origin == "self", entry.next_at or 0, entry.id)))


def legacy_entries(rows):
    return tuple(AgendaEntry("task:" + row["id"], "legacy", _short(row["state"], 30),
                             _short(row["goal"])) for row in rows[:10])
