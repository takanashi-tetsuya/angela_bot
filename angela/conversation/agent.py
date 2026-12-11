"""The one agent loop: the model calls tools until it calls the turn's final tool.

Every model route, surface and background job uses this loop. Owner turns end
with ``respond``; reflection ends with ``reflect``. Each step goes to the turn's
journal when one is given, so the loop can pick a turn up again where it stopped.
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from angela.config import Task
from angela.domain import Action, Emotion, Reply, ToolResult
from angela.llm import LLM, ToolCall
from angela.tools import ToolContext, ToolRegistry

from .events import INTERRUPTED, NOT_RUN_BUDGET, RESULT_ID, Journal, pair_tool_calls

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class FinalTool:
    name: str
    schema: dict[str, Any]
    nudge: str


RESPOND = FinalTool("respond", {
    "type": "function",
    "function": {
        "name": "respond",
        "description": "Send your final reply to the owner and end this turn. Call it alone, after any other tools.",
        "parameters": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "What you say to the owner."},
                "emotion": {"type": "string", "enum": [e.value for e in Emotion]},
                "action": {"type": "string", "enum": [a.value for a in Action if a is not Action.WALK]},
            },
            "required": ["text", "emotion"],
            "additionalProperties": False,
        },
    },
}, "Tool budget used up. Call `respond` now with your best answer from what you have.")

REFLECT = FinalTool("reflect", {
    "type": "function",
    "function": {
        "name": "reflect",
        "description": "Finish this private reflection. Call it alone, after any other tools.",
        "parameters": {
            "type": "object",
            "properties": {
                "thought": {"type": "string", "description": "A short private note to yourself."},
                "message": {"type": "string",
                            "description": "A message to send the owner now, or an empty string."},
            },
            "required": ["thought", "message"],
            "additionalProperties": False,
        },
    },
}, "Tool budget used up. Call `reflect` now.")

NOT_SENT = ("Not sent: you called `{name}` together with other tools in one step. Their results are above. "
            "Call `{name}` again, on its own, with an answer that uses them.")

Fit = Callable[[list[dict[str, Any]], list[dict[str, Any]]], Awaitable[list[dict[str, Any]]]]


@dataclass(slots=True)
class AgentResult:
    final: dict[str, Any] = field(default_factory=dict)
    text: str = ""
    tool_calls: list[str] = field(default_factory=list)
    pending_approvals: list[str] = field(default_factory=list)

    @property
    def reply(self) -> Reply:
        return reply_from(self.final) if self.final else Reply(text=self.text.strip())


def reply_from(arguments: dict[str, Any]) -> Reply:
    text = str(arguments.get("text") or "").strip()
    try:
        emotion = Emotion(arguments.get("emotion", "neutral"))
    except ValueError:
        emotion = Emotion.NEUTRAL
    try:
        action = Action(arguments.get("action") or "speak")
    except ValueError:
        action = Action.SPEAK
    return Reply(text=text, emotion=emotion, action=action)


class AgentLoop:
    def __init__(self, llm: LLM, tools: ToolRegistry, max_steps: int) -> None:
        self.llm = llm
        self.tools = tools
        self.max_steps = max_steps

    async def run(self, messages: list[dict[str, Any]], context: ToolContext, *, task: Task = "chat",
                  final: FinalTool = RESPOND, journal: Journal | None = None, fit: Fit | None = None) -> AgentResult:
        result = AgentResult()
        replay = journal.replay() if journal else None
        if replay and replay.final is not None:
            result.final = replay.final
            return result
        schemas = self.tools.schemas(background=context.background) + [final.schema]
        messages = list(messages)
        step = 0
        if replay:
            messages += replay.messages
            step = replay.steps
            # The last step stopped between its tool calls: finish the ones without a result.
            for call_id, (name, arguments, started) in replay.open_calls.items():
                if started and self.tools.has_side_effects(name):
                    content = INTERRUPTED
                    messages.append(_result(call_id, content, journal.tool_finished(call_id, name, content)
                                            if journal else None))
                else:
                    await self._call(ToolCall(call_id, name, arguments, ""), context, final, result, messages,
                                     journal)
        while True:
            final_step = step >= self.max_steps
            # On the last step only the final tool is offered, so the turn cannot end on an unanswered call.
            offered = [final.schema] if final_step else schemas
            request = messages if not final_step else [*messages, {"role": "user", "content": final.nudge}]
            request = pair_tool_calls(request)
            if fit is not None:
                request = await fit(request, offered)
            completion = await self.llm.complete(task, request, tools=offered)
            step += 1
            calls = completion.tool_calls
            finals = [call for call in calls if call.name == final.name]
            if finals and len(finals) == len(calls):
                if journal:
                    journal.model(completion.as_message())
                    journal.final(finals[0].arguments)
                result.final = finals[0].arguments
                return result
            if not calls or final_step:
                message = completion.as_message()
                if journal:
                    journal.model(message)
                    # Calls the model made anyway on the last step are answered, never left open.
                    for call in calls:
                        if call.name != final.name:
                            journal.tool_finished(call.id, call.name, NOT_RUN_BUDGET)
                if finals:
                    result.final = finals[0].arguments
                else:
                    result.text = completion.content
                if journal:
                    journal.final(result.final or {"text": completion.content.strip()})
                return result
            message = completion.as_message()
            if journal:
                journal.model(message)
            messages.append(message)
            for call in calls:
                await self._call(call, context, final, result, messages, journal)

    async def _call(self, call: ToolCall, context: ToolContext, final: FinalTool, result: AgentResult,
                    messages: list[dict[str, Any]], journal: Journal | None) -> None:
        if call.name == final.name:
            outcome = ToolResult(NOT_SENT.format(name=final.name))
        else:
            if journal and self.tools.has_side_effects(call.name):
                journal.tool_started(call.id, call.name)
            outcome = await self.tools.call(call.name, call.arguments, context)
            result.tool_calls.append(call.name)
            if outcome.pending_approval:
                result.pending_approvals.append(outcome.pending_approval)
        event_id = journal.tool_finished(call.id, call.name, outcome.content) if journal else None
        messages.append(_result(call.id, outcome.content, event_id))


def _result(call_id: str, content: str, event_id: int | None) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "tool", "tool_call_id": call_id, "content": content}
    if event_id is not None:
        message[RESULT_ID] = event_id  # where the full text is kept; never sent to the model
    return message
