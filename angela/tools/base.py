"""Tools the model may call, described once with a JSON Schema."""
from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from angela.domain import Reply, ToolResult, VoiceOptions

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ToolContext:
    platform: str
    # The owner's words that started this run; the Guardian judges authorization from them.
    owner_request: str
    background: bool = False
    send: Callable[[Reply], Awaitable[str]] | None = None
    blocked: frozenset[str] = frozenset()
    message_id: int | None = None
    voices: VoiceOptions | None = None


Handler = Callable[[dict[str, Any], ToolContext], Awaitable[ToolResult]]


@dataclass(frozen=True, slots=True)
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: Handler
    # Background runs (Mind) only get tools marked safe for them.
    background: bool = True
    # Changes something outside the turn (runs a command, writes a file, schedules, saves a memory).
    # Such a call is never repeated after a restart if it had already started.
    side_effects: bool = False

    def schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {"name": self.name, "description": self.description, "parameters": self.parameters},
        }


def params(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required if required is not None else list(properties),
        "additionalProperties": False,
    }


@dataclass(slots=True)
class ToolRegistry:
    tools: dict[str, Tool] = field(default_factory=dict)

    def add(self, tool: Tool) -> None:
        if tool.name in self.tools:
            raise ValueError(f"duplicate tool {tool.name}")
        self.tools[tool.name] = tool

    def extend(self, tools: list[Tool]) -> None:
        for tool in tools:
            self.add(tool)

    def schemas(self, *, background: bool = False, blocked: frozenset[str] = frozenset()) -> list[dict[str, Any]]:
        # Keep the shared tools in the same prefix for chat and background jobs.
        ordered = sorted(self.tools.values(), key=lambda tool: (not tool.background, tool.name))
        return [tool.schema() for tool in ordered
                if tool.name not in blocked and (tool.background or not background)]

    def has_side_effects(self, name: str) -> bool:
        tool = self.tools.get(name)
        return tool is None or tool.side_effects

    async def call(self, name: str, arguments: dict[str, Any], context: ToolContext) -> ToolResult:
        tool = self.tools.get(name)
        if tool is None or name in context.blocked or (context.background and not tool.background):
            return ToolResult(f"error: tool {name!r} is not available")
        if "_invalid_json" in arguments:
            return ToolResult("error: arguments were not valid JSON")
        missing = [key for key in tool.parameters.get("required", []) if key not in arguments]
        if missing:
            return ToolResult(f"error: missing arguments {missing}")
        try:
            return await tool.handler(arguments, context)
        except Exception as exc:  # noqa: BLE001 - a failing tool becomes an observation, not a crash
            log.exception("tool %s failed", name)
            return ToolResult(f"error: {type(exc).__name__}: {exc}")


def as_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)
