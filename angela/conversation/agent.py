"""The one agent loop: the model calls tools until it calls the turn's final tool.

Every model route, surface and background job uses this loop. Owner turns end
with ``respond`` or ``end_turn``. Reflection ends with ``reflect``. Each step goes to the turn's
journal when one is given, so the loop can pick a turn up again where it stopped.
"""
from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from angela.config import Task
from angela.domain import Action, Emotion, Reply, ToolResult, VoiceOptions
from angela.llm import LLM, ToolCall
from angela.tools import Tool, ToolContext, ToolRegistry
from angela.tools.base import params

from .events import INTERRUPTED, NOT_RUN_BUDGET, RESULT_ID, Journal, pair_tool_calls

log = logging.getLogger(__name__)


def _extend(schema: dict, fields: dict, *, required: tuple[str, ...] = ()) -> dict:
    """Keep the shared tool definition intact when adding turn-specific parameters."""
    function = schema["function"]
    parameters = function["parameters"]
    extended = {**parameters, "properties": {**parameters["properties"], **fields},
                "required": [*parameters["required"], *required]}
    return {**schema, "function": {**function, "parameters": extended}}


def _with_voice(schema: dict, voices: VoiceOptions) -> dict:
    fields = {
        "voice": {"type": "string", "enum": list(voices.styles),
                  "description": "Choose the spoken tone for this message independently of facial emotion."},
        "voice_intensity": {"type": "number", "minimum": 0, "maximum": 1,
                            "description": "0 is neutral, 1 is full expression. Default 0.75."},
    }
    required = ("voice",) if schema["function"]["name"] in ("respond", "send_message") else ()
    return _extend(schema, fields, required=required)


@dataclass(frozen=True, slots=True)
class FinalTool:
    name: str
    schema: dict[str, Any]
    nudge: str

    def optional(self, **fields: dict) -> FinalTool:
        return FinalTool(self.name, _extend(self.schema, fields), self.nudge)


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


async def _send(args: dict, context: ToolContext) -> ToolResult:
    if not context.send:
        return ToolResult("unavailable")
    if not isinstance(args["text"], str):
        return ToolResult("error: expected message text")
    voice = context.voices.select(args) if context.voices else None
    return ToolResult(await context.send(Reply(args["text"].strip(), voice=voice)))


SEND_MESSAGE = Tool("send_message", "Send a distinct progress message now, then continue working.",
                    params({"text": {"type": "string"}}), _send, background=False, side_effects=True)
END_TURN = "end_turn"
END_WAKE = FinalTool("end_wake", {
    "type": "function",
    "function": {
        "name": "end_wake",
        "description": "Save progress. Leave message empty to stay quiet, next_minutes zero to stop or follow the schedule.",
        "parameters": params({"checkpoint": {"type": "string", "maxLength": 1000},
                              "message": {"type": "string"},
                              "next_minutes": {"type": "integer", "minimum": 0, "maximum": 10080}}),
    },
}, "Save your progress now with end_wake.")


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
    voices: VoiceOptions | None = None

    @property
    def silent(self) -> bool:
        return self.final.get("_silent") is True

    @property
    def reply(self) -> Reply:
        return reply_from(self.final or {"text": self.text}, self.voices)

    @property
    def outreach(self) -> Reply | None:
        text = str(self.final.get("message") or "").strip()
        if not text:
            return None
        voice = self.voices.select(self.final) if self.voices else None
        return Reply(text, Emotion.SOFT, voice=voice)


def reply_from(arguments: dict[str, Any], voices: VoiceOptions | None = None) -> Reply:
    text = str(arguments.get("text") or "").strip()
    # Some small models spell out a reply in plain text. Decode only the display string,
    # never execute a tool or accept private state fields from prose.
    if arguments.keys() == {"text"} and text.startswith('respond "'):
        try:
            line = text.removeprefix("respond ").splitlines()[0]
            spoken, end = json.JSONDecoder().raw_decode(line)
            emotion = Emotion(line[end:].strip() or "neutral")
            return Reply(spoken.strip(), emotion)
        except ValueError:
            pass
    try:
        emotion = Emotion(arguments.get("emotion", "neutral"))
    except ValueError:
        emotion = Emotion.NEUTRAL
    try:
        action = Action(arguments.get("action") or "speak")
    except ValueError:
        action = Action.SPEAK
    voice = voices.select(arguments) if voices else None
    return Reply(text=text, emotion=emotion, action=action, voice=voice)


class AgentLoop:
    def __init__(self, llm: LLM, tools: ToolRegistry, max_steps: int) -> None:
        self.llm = llm
        self.tools = tools
        self.max_steps = max_steps

    def schemas(self, context: ToolContext, final: FinalTool = RESPOND) -> list[dict[str, Any]]:
        tools = self.tools.schemas(background=context.background, blocked=context.blocked)
        if context.send:
            tools.append({"type": "function", "function": {
                "name": END_TURN, "description": "End silently when no further reply is needed. Call alone.",
                "parameters": params({})}})
        tools.append(final.schema)
        if context.voices:
            for index, schema in enumerate(tools):
                if schema["function"]["name"] in (SEND_MESSAGE.name, final.name):
                    tools[index] = _with_voice(schema, context.voices)
        return tools

    async def run(self, messages: list[dict[str, Any]], context: ToolContext, *, task: Task = "chat",
                  final: FinalTool = RESPOND, journal: Journal | None = None, fit: Fit | None = None) -> AgentResult:
        result = AgentResult(voices=context.voices)
        replay = journal.replay() if journal else None
        if replay and replay.final is not None:
            result.final = replay.final
            return result
        schemas = self.schemas(context, final)
        endings = {final.name, END_TURN} if context.send else {final.name}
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
            offered = schemas[-len(endings):] if final_step else schemas
            request = messages if not final_step else [*messages, {"role": "user", "content": final.nudge}]
            request = pair_tool_calls(request)
            if fit is not None:
                request = await fit(request, offered)
            completion = await self.llm.complete(task, request, tools=offered)
            step += 1
            calls = completion.tool_calls
            finals = [call for call in calls if call.name in endings]
            answer = {}
            if finals:
                answer = ({"_silent": True} if finals[0].name == END_TURN else
                          {k: v for k, v in finals[0].arguments.items() if not k.startswith("_")})
            if not calls or final_step or len(finals) == len(calls):
                message = completion.as_message()
                if journal:
                    journal.model(message)
                    # Calls the model made anyway on the last step are answered, never left open.
                    for call in calls:
                        if call.name not in endings:
                            journal.tool_finished(call.id, call.name, NOT_RUN_BUDGET)
                if finals:
                    result.final = answer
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
        if call.name == final.name or (context.send and call.name == END_TURN):
            outcome = ToolResult(NOT_SENT.format(name=call.name))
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
