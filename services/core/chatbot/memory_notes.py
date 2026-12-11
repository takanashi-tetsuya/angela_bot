"""Owner-bound, bounded memory consolidation; no arbitrary file operations."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from threading import RLock
from tempfile import NamedTemporaryFile
from services.core.personal_dialogue_turn import DialogueRead
from .tool_description import ToolDefinition, ToolDescription

MAX_NOTES = 12
MAX_CONTENT = 1000
MAX_CONTEXT = 12000
ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}\Z")
KINDS = {"user_fact", "angela_inference", "unconfirmed"}
REQUIRED_FIELDS = ("id", "revision", "kind", "content")

MEMORY_NOTE_TOOL = ToolDefinition(
    name=DialogueRead.MEMORY_NOTE.value,
    description=ToolDescription(
        purpose="Create or revise a lasting topic in consolidated memory notes.",
        use_when="Keep or revise your own observations, plans and research progress, or save durable evidence about the user.",
        observation="ok: updated note and its new revision. Use that revision for subsequent edits. Denied: correct the validation error or stale revision and try again.",
        limits="You can save or revise notes repeatedly in the same turn. Your own notes need no source IDs. Use direct user sources for user_fact and keep valid references whenever a note depends on a source.",
    ),
    properties={
        "id": {"type": "string", "pattern": "^[a-z0-9][a-z0-9_-]{0,47}$",
               "description": "Stable lowercase topic ID; reuse the ID shown in existing notes when revising."},
        "revision": {"type": "integer", "minimum": 0,
                     "description": "0 for a new note; otherwise the current revision displayed in its note."},
        "kind": {"type": "string", "enum": sorted(KINDS),
                 "description": "user_fact for directly supported user statements; angela_inference for your own observations, interpretations or plans; unconfirmed for uncertain information."},
        "content": {"type": "string", "minLength": 1, "maxLength": MAX_CONTENT,
                    "description": "Concise revised note, preserving relevant context and corrections. Replaces this topic's previous text."},
        "source_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 8,
                       "description": "Optional for independent notes. Omit to retain an existing note's sources. Provide actual source IDs when a note depends on evidence. A user_fact requires at least one direct user source."},
    },
    required=REQUIRED_FIELDS,
    prompt_guidance=(
        "For an explicit request to save or update a lasting note, use memory_note_upsert "
        "rather than merely describing the intended note."
    ),
)


MEMORY_NOTE_DELETE_TOOL = ToolDefinition(
    name=DialogueRead.MEMORY_NOTE_DELETE.value,
    description=ToolDescription(
        purpose="Delete one of your consolidated memory notes.",
        use_when="A note is obsolete, duplicated, or no longer worth keeping.",
        observation="ok: the selected note was deleted. empty: it is already absent. denied: use the current revision to resolve a conflict.",
        limits="Choose one note by ID and revision from your current notes or a recent tool receipt. This only operates on the consolidated notes you manage.",
    ),
    properties={"id": MEMORY_NOTE_TOOL.properties["id"],
                "revision": {"type": "integer", "minimum": 1, "description": "Current revision of the note to delete."}},
)


class MemoryNotes:
    """One shared RAM-first note document with atomic checkpoint on shutdown."""

    def __init__(self, path: Path, owner: str, *, auto_flush: bool = False):
        self.path = Path(path)
        self.owner = owner
        self._auto_flush = bool(auto_flush)
        self._lock = RLock()
        self._notes: dict[str, dict] = {}
        self._revision_cursor = 0
        self._dirty = False
        self._forgotten: set[str] = set()
        if self.path.exists():
            if self.path.stat().st_size > MAX_CONTEXT * 8:
                raise ValueError("Memory note document exceeds storage limit")
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if data.get("version") != 1 or data.get("owner") != owner:
                raise ValueError("Memory note document belongs to a different owner or format")
            rows = data.get("notes")
            if not isinstance(rows, list) or len(rows) > MAX_NOTES:
                raise ValueError("Invalid memory note document")
            cursor = data.get("revision_cursor", 0)
            if type(cursor) is not int or cursor < 0:
                raise ValueError("Invalid note revision cursor")
            self._revision_cursor = cursor
            for row in rows:
                if not isinstance(row, dict) or not isinstance(row.get("revision"), int) or row["revision"] < 1:
                    raise ValueError("Invalid memory note revision")
                sources = row.get("source_ids", [])
                self._validate({**{k: row[k] for k in REQUIRED_FIELDS}, "source_ids": sources})
                if row["kind"] == "user_fact" and not sources:
                    raise ValueError("User facts require direct user sources")
                if row["id"] in self._notes:
                    raise ValueError("Duplicate note")
                self._notes[row["id"]] = {**row, "source_ids": sources}
                self._revision_cursor = max(self._revision_cursor, row["revision"])
            if len(self.context()) > MAX_CONTEXT:
                raise ValueError("Memory note document exceeds context limit")

    @staticmethod
    def _validate(args):
        if not isinstance(args, dict) or set(args) - {"source_ids"} != set(REQUIRED_FIELDS):
            raise ValueError("Invalid note fields")
        if not isinstance(args["id"], str) or not ID.fullmatch(args["id"]):
            raise ValueError("Invalid topic ID")
        if type(args["revision"]) is not int or args["revision"] < 0:
            raise ValueError("Invalid revision")
        if args["kind"] not in KINDS:
            raise ValueError("Invalid note kind")
        content = args["content"]
        if not isinstance(content, str) or not content.strip() or len(content) > MAX_CONTENT:
            raise ValueError("Invalid note content")
        ids = args.get("source_ids", [])
        if (not isinstance(ids, list) or len(ids) > 8 or
                not all(isinstance(x, str) and 0 < len(x) <= 128 for x in ids) or len(set(ids)) != len(ids)):
            raise ValueError("Invalid source IDs")

    def context(self):
        with self._lock:
            return json.dumps({"kind": "consolidated_memory_notes",
                               "notes": list(self._notes.values())}, ensure_ascii=False)

    def snapshot_notes(self, *, max_chars: int = 2400) -> list[dict[str, str]]:
        """Return bounded read-only summaries suitable for background MindRuntime context."""
        with self._lock:
            rows = sorted(
                self._notes.values(),
                key=lambda r: str(r.get("updated_at", "")),
                reverse=True,
            )
            out: list[dict[str, str]] = []
            used = 0
            for row in rows:
                entry = {
                    "id": str(row.get("id", "")),
                    "kind": str(row.get("kind", "")),
                    "content": str(row.get("content", ""))[:400],
                }
                cost = len(entry["id"]) + len(entry["kind"]) + len(entry["content"]) + 24
                if out and used + cost > max_chars:
                    break
                out.append(entry)
                used += cost
            return out

    def upsert(self, args, allowed_sources, *, fact_sources=()):
        try:
            self._validate(args)
        except (ValueError, KeyError, TypeError):
            return {"status": "denied", "reason": "Invalid note fields"}
        with self._lock:
            old = self._notes.get(args["id"])
            if args["revision"] != (old["revision"] if old else 0):
                return {"status": "denied", "reason": "Revision conflict; retry using current note", "current": old}
            allowed = set(allowed_sources)
            facts = set(fact_sources)
            if old:
                allowed.update(old["source_ids"])
                if old["kind"] == "user_fact":
                    facts.update(old["source_ids"])
            sources = args.get("source_ids", old["source_ids"] if old else [])
            invalid = [ref for ref in sources if ref in self._forgotten or ref not in allowed]
            if invalid:
                return {"status": "denied", "reason": "Use only supplied source IDs. Cite the relevant human message or recall it first.",
                        "invalid_source_ids": invalid}
            if args["kind"] == "user_fact" and (not sources or not set(sources) <= facts):
                return {"status": "denied", "reason": "User facts require direct user sources"}
            if not old and len(self._notes) >= MAX_NOTES:
                return {"status": "denied", "reason": "Note limit reached; consolidate an existing topic"}
            # A recreated ID must never match delayed requests for its previous incarnation.
            revision = old["revision"] + 1 if old else self._revision_cursor + 1
            row = {**args, "content": args["content"].strip(),
                   "source_ids": list(sources), "revision": revision,
                   "updated_at": datetime.now(timezone.utc).isoformat()}
            replacement = dict(self._notes)
            replacement[row["id"]] = row
            if len(json.dumps({"kind": "consolidated_memory_notes", "notes": list(replacement.values())}, ensure_ascii=False)) > MAX_CONTEXT:
                return {"status": "denied", "reason": "Note context limit reached; shorten an existing note"}
            self._commit_locked(replacement, revision=revision)
            return {"status": "ok", "note": {**row, "source_ids": list(sources)}}

    def delete(self, args):
        if (not isinstance(args, dict) or set(args) != {"id", "revision"}
                or not isinstance(args["id"], str) or not ID.fullmatch(args["id"])
                or type(args["revision"]) is not int or args["revision"] < 1):
            return {"status": "denied", "reason": "Provide the note's ID and current revision"}
        with self._lock:
            current = self._notes.get(args["id"])
            if current is None:
                return {"status": "empty", "id": args["id"], "reason": "The note is already absent"}
            if current["revision"] != args["revision"]:
                return {"status": "denied", "reason": "Revision conflict; check the current note before deleting",
                        "current": {**current, "source_ids": list(current["source_ids"])}}
            remaining = dict(self._notes)
            del remaining[args["id"]]
            self._commit_locked(remaining, durable=True)
            return {"status": "ok", "id": args["id"], "deleted_revision": current["revision"]}

    def _commit_locked(self, notes, *, revision=0, durable=False):
        previous = (self._notes, self._revision_cursor, self._dirty)
        self._notes = notes
        self._revision_cursor = max(self._revision_cursor, revision)
        self._dirty = True
        if self._auto_flush or durable:
            try:
                self._flush_locked()
            except Exception:
                self._notes, self._revision_cursor, self._dirty = previous
                raise

    def forget_source(self, source_id):
        """Explicit deletion is durable immediately, unlike routine writes."""
        with self._lock:
            self._forgotten.add(source_id)
            remaining = {key: row for key, row in self._notes.items()
                         if source_id not in row["source_ids"]}
            if remaining != self._notes:
                self._notes = remaining
                self._dirty = True
            self.close()

    def _flush_locked(self):
        if not self._dirty:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent, delete=False) as fp:
                tmp = Path(fp.name)
                json.dump({"version": 1, "owner": self.owner, "revision_cursor": self._revision_cursor,
                           "notes": list(self._notes.values())},
                          fp, ensure_ascii=False, indent=2)
                fp.flush()
                os.fsync(fp.fileno())
            os.replace(tmp, self.path)
            self._dirty = False
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)

    def close(self):
        with self._lock:
            self._flush_locked()


def source_ids(turn, owner_id):
    """Trust only IDs present in this private turn, not guessed IDs or note prose."""
    facts = set(getattr(turn, "prepared_note_sources", ()))
    for msg in turn.messages[-1:]:
        if msg.role == "user" and isinstance(msg.message_id, str) and msg.message_id:
            facts.add(msg.message_id)
    available = set(facts)
    for key in ("events", "claims", "history", "clarifications", "memories"):
        for row in turn.memory.raw_result.get(key, ()) or ():
            if not isinstance(row, dict):
                continue
            ref = row.get("id") or row.get("source_id")
            if isinstance(ref, str) and ref:
                available.add(ref)
                if key == "events" and row.get("speaker") == owner_id:
                    facts.add(ref)
    return available, facts
