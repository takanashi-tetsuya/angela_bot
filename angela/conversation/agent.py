"""The one agent loop: the model calls tools until it calls ``respond``.

Every model route, surface and background job uses this loop. There is no
second pipeline for models without tool support; such routes are not supported.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from angela.config import Task
from angela.domain import Action, Emotion, Reply
from angela.llm import LLM, ToolCall
from angela.tools import ToolContext, ToolRegistry

log = logging.getLogger(__name__)

RESPOND = {
    "type": "function",
    "function": {
        "name": "respond",
        "description": "Send your final reply to the owner and end this turn.",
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
}

FINAL_NUDGE = "Tool budget used up. Call `respond` now with your best answer from what you have."


@dataclass(slots=True)
class AgentResult:
    reply: Reply
    tool_calls: list[str] = field(default_factory=list)
    pending_approvals: list[str] = field(default_factory=list)


def _reply_from(call: ToolCall) -> Reply:
    text = str(call.arguments.get("text") or "").strip()
    try:
        emotion = Emotion(call.arguments.get("emotion", "neutral"))
    except ValueError:
        emotion = Emotion.NEUTRAL
    try:
        action = Action(call.arguments.get("action") or "speak")
    except ValueError:
        action = Action.SPEAK
    return Reply(text=text, emotion=emotion, action=action)


class AgentLoop:
    def __init__(self, llm: LLM, tools: ToolRegistry, max_steps: int) -> None:
        self.llm = llm
        self.tools = tools
        self.max_steps = max_steps

    async def run(self, messages: list[dict[str, Any]], context: ToolContext, *, task: Task = "chat") -> AgentResult:
        result = AgentResult(reply=Reply(text=""))
        schemas = self.tools.schemas(background=context.background) + [RESPOND]
        for step in range(self.max_steps + 1):
            final_step = step == self.max_steps
            if final_step:
                messages = [*messages, {"role": "user", "content": FINAL_NUDGE}]
            completion = await self.llm.complete(task, messages, tools=schemas)
            respond = next((call for call in completion.tool_calls if call.name == "respond"), None)
            if respond is not None:
                result.reply = _reply_from(respond)
                break
            if not completion.tool_calls or final_step:
                result.reply = Reply(text=completion.content.strip())
                break
            messages = [*messages, completion.as_message()]
            for call in completion.tool_calls:
                outcome = await self.tools.call(call.name, call.arguments, context)
                result.tool_calls.append(call.name)
                if outcome.pending_approval:
                    result.pending_approvals.append(outcome.pending_approval)
                messages.append({"role": "tool", "tool_call_id": call.id, "content": outcome.content})
        if not result.reply.text:
            log.warning("model returned an empty reply after tools %s", result.tool_calls)
        return result
