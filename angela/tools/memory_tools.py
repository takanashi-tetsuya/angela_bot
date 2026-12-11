"""Let the model search, add and remove long-term memories."""
from __future__ import annotations

from angela.domain import ToolResult
from angela.memory import MemoryService

from .base import Tool, ToolContext, as_json, params


def memory_tools(memory: MemoryService) -> list[Tool]:
    async def recall(args: dict, _: ToolContext) -> ToolResult:
        items = await memory.search(str(args["query"]), int(args.get("limit") or 8))
        return ToolResult(as_json([{"id": i.id, "memory": i.text, "score": None if i.score is None else round(i.score, 3)} for i in items])
                          if items else "nothing relevant remembered")

    async def remember(args: dict, _: ToolContext) -> ToolResult:
        await memory.remember(str(args["fact"]))
        return ToolResult("remembered")

    async def forget(args: dict, context: ToolContext) -> ToolResult:
        if context.background:
            return ToolResult("error: only the owner can ask to forget")
        return ToolResult("forgotten" if await memory.forget(str(args["id"])) else "no memory with that id")

    return [
        Tool("recall_memory", "Search long-term memories about the owner.",
             params({"query": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 20}},
                    required=["query"]), recall),
        Tool("remember", "Save one durable fact the owner told you or asked you to remember.",
             params({"fact": {"type": "string"}}), remember),
        Tool("forget_memory", "Delete a memory by id when the owner asks you to forget it.",
             params({"id": {"type": "string"}}), forget, background=False),
    ]
