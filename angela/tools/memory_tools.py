"""Let the model search, add and remove long-term memories, keep working notes and search old messages."""
from __future__ import annotations

import logging

from angela.conversation.history import History
from angela.domain import ToolResult
from angela.infra import clock
from angela.memory import MemoryService
from angela.memory.notes import NotesStore
from angela.memory.writer import MemoryWriter

from .base import Tool, ToolContext, as_json, params

log = logging.getLogger(__name__)


def memory_tools(memory: MemoryService, writer: MemoryWriter | None = None) -> list[Tool]:
    async def recall(args: dict, _: ToolContext) -> ToolResult:
        items = await memory.search(str(args["query"]), int(args.get("limit") or 8))
        return ToolResult(as_json([{"id": i.id, "memory": i.text, "score": None if i.score is None else round(i.score, 3)} for i in items])
                          if items else "nothing relevant remembered")

    async def remember(args: dict, _: ToolContext) -> ToolResult:
        fact = str(args["fact"]).strip()
        metadata = {"source": "owner_asked", "said_at": clock.iso(clock.utcnow())}
        try:
            await memory.remember(fact, metadata)
        except Exception as exc:  # noqa: BLE001 - keep it for a later retry
            if writer is None:
                raise
            log.warning("remember failed, queued for retry: %s", exc)
            writer.fact(fact, "owner_asked")
            return ToolResult("queued: memory is busy, it will be saved shortly")
        return ToolResult("remembered")

    async def forget(args: dict, context: ToolContext) -> ToolResult:
        return ToolResult("forgotten" if await memory.forget(str(args["id"])) else "no memory with that id")

    return [
        Tool("recall_memory", "Search long-term memories about the owner.",
             params({"query": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 20}},
                    required=["query"]), recall),
        Tool("remember", "Save one durable fact the owner told you or asked you to remember, in the owner's sense. "
             "Never save your own guesses or the persona's fictional background here; use a note for a guess.",
             params({"fact": {"type": "string"}}), remember, background=False, side_effects=True),
        Tool("forget_memory", "Delete a memory by id when the owner asks you to forget it.",
             params({"id": {"type": "string"}}), forget, background=False, side_effects=True),
    ]


def note_tools(notes: NotesStore) -> list[Tool]:
    async def add(args: dict, _: ToolContext) -> ToolResult:
        try:
            note = notes.add(str(args["text"]), str(args["source"]), by="angela")
        except ValueError as exc:
            return ToolResult(f"error: {exc}")
        return ToolResult(f"added note #{note.id}")

    async def revise(args: dict, _: ToolContext) -> ToolResult:
        try:
            note = notes.revise(int(args["id"]), str(args["text"]), args.get("source") or None, by="angela")
        except KeyError:
            return ToolResult("error: no active note with that id")
        except ValueError as exc:
            return ToolResult(f"error: {exc}")
        return ToolResult(f"revised note #{note.id}")

    async def delete(args: dict, _: ToolContext) -> ToolResult:
        return ToolResult("deleted" if notes.delete(int(args["id"]), by="angela") else "no active note with that id")

    source = {"type": "string", "enum": ["owner", "inferred"],
              "description": "owner: the owner said it. inferred: your own guess or conclusion."}
    return [
        Tool("note_add",
             "Add a short working note you will see on every turn: an ongoing matter, a plan, a follow-up, or "
             "something about the owner that matters right now. Say whether the owner said it or you inferred it.",
             params({"text": {"type": "string"}, "source": source}), add, side_effects=True),
        Tool("note_update", "Revise one of your working notes by id, e.g. when a plan changed or a guess was confirmed.",
             params({"id": {"type": "integer"}, "text": {"type": "string"}, "source": source},
                    required=["id", "text"]), revise, side_effects=True),
        Tool("note_delete", "Delete a working note that no longer matters, or when the owner asks.",
             params({"id": {"type": "integer"}}), delete, background=False, side_effects=True),
    ]


def history_tools(history: History, zone) -> list[Tool]:
    async def search(args: dict, _: ToolContext) -> ToolResult:
        terms = [str(term) for term in args.get("terms") or []]
        rows = history.search(terms, int(args.get("limit") or 10))
        if not rows:
            return ToolResult("no earlier message contains all of those words")
        lines = []
        for row in rows:
            stamp = row.message.at.astimezone(zone).strftime("%Y-%m-%d %H:%M")
            who = "owner" if row.message.role == "user" else "you"
            lines.append(f"[{stamp} via {row.message.platform}] {who}: {row.message.text[:500]}")
        return ToolResult("\n".join(lines))

    return [Tool("search_history",
                 "Search the whole conversation with the owner, including parts no longer in your context, for "
                 "messages that contain every one of the given words.",
                 params({"terms": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 5},
                         "limit": {"type": "integer", "minimum": 1, "maximum": 30}}, required=["terms"]), search)]
