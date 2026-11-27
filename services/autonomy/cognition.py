"""Event-driven model proposals for a finite repertoire of local desktop behaviors."""
from __future__ import annotations

import asyncio
import json
import math
import time

from packages.protocol.contracts.presentation import AVATAR_EMOTIONS
from .model import ACTIONS, ATTENTION, Decision


# Only categorical and measured context may cross the model boundary. Chat text,
# captions, app titles, external documents, cursor coordinates and file paths stay local.
_CATEGORIES = {
    "emotion": {*AVATAR_EMOTIONS, "fear"},
    "attention": set(ATTENTION), "attention_target": set(ATTENTION),
    "action": set(ACTIONS), "activity": set(ACTIONS) | {"conversation", "working", "listening", "speaking", "thinking"},
    "status": {"completed", "failed", "cancelled", "interrupted", "running", "paused", "awaiting_approval"},
}
_NUMBERS = {"idle_seconds", "idle_duration", "intensity", "importance", "energy", "relationship_revision", "revision",
            "elapsed", "distance", "affinity", "fatigue", "curiosity", "seconds_since_interaction"}
_FLAGS = {"busy", "silent", "visible", "user_present", "speaking", "thinking", "working", "listening",
          "interacting", "on_screen", "quiet", "verified", "movement_allowed", "user_busy"}
_SIGNALS = {
    "user_interaction", "user.interaction", "user.message", "task_completed", "agent.task_completed",
    "task_failed", "agent.task_failed", "task.verified", "task_change", "task.changed", "idle", "long_idle",
    "idle_timeout", "idle.elapsed", "idle.long", "emotion", "emotion.changed", "avatar.emotion",
    "reflection", "action.completed", "action.failed", "action.interrupted", "behavior.result",
    "user_returned", "user.returned", "attention.changed", "context.changed", "environment.changed",
    "screen.changed", "approval", "psychology_changed", "welcome_back", "action_unavailable", "agent.awaiting_approval", "reminder", "manual", "wake",
}


def _measured(raw):
    result = {}
    for key, value in raw.items():
        if key in _CATEGORIES and isinstance(value, str) and value in _CATEGORIES[key]:
            result[key] = value
        elif key in _NUMBERS and type(value) in (int,float) and math.isfinite(value):
            result[key] = round(max(-100000, min(100000, value)), 3)
        elif key in _FLAGS and type(value) is bool:
            result[key] = value
    return result


async def model_decision(request):
    """Use one configured model, a fixed output schema and a small completion budget."""
    from services.core.chatbot.llm.engine import EngineFactory, LLMEngine, Message

    selected = EngineFactory.create("chat_fast")
    engine = LLMEngine(selected.configs[:1], max_retries=1, retry_delay=0, async_http=True)
    prompt = ("Select one high-level desktop behavior from allowed. Goal and reason are short proposed intentions. "
              "Use the provided measurements only. Quiet idle is a valid choice. Speech is an advisory boolean. "
              "Return exactly one JSON object matching this schema. No tools or commands are available.\n"
              + json.dumps(Decision.model_json_schema(), ensure_ascii=False))
    result = await engine.generate_response(messages=[Message(role="user", content=json.dumps(request))],
        task_context="autonomy:behavior", system_prompt=prompt,
        request_options={"max_tokens": 384, "temperature": 0.35, "response_format": {"type": "json_object"}})
    if getattr(result, "finish_reason", "stop") not in {"stop", "end_turn"}:
        raise ValueError("Incomplete behavior decision")
    if len(str(result).encode()) > 4096:
        raise ValueError("Behavior decision too large")
    return Decision.model_validate_json(str(result))


class Cognition:
    def __init__(self, store, owner, provider=None, *, clock=time.time, timeout=12, min_interval=60, retry_delay=30):
        if (not all(math.isfinite(n) for n in (timeout, min_interval, retry_delay))
                or timeout <= 0 or min_interval < 0 or retry_delay <= 0):
            raise ValueError("Expected a bounded decision deadline and retry policy")
        self.store, self.owner = store, owner
        self.provider = model_decision if provider is None else provider
        self.clock, self.timeout = clock, timeout
        self.min_interval, self.retry_delay = min_interval, retry_delay
        self._job = None
        self._closed = False

    def offer(self, kind, payload=None):
        if self._closed:
            return
        safe_kind = kind if kind in _SIGNALS else "context.changed"
        self.store.offer(self.owner, safe_kind, _measured(payload or {}))

    async def decide(self, allowed, *, context=None, visual_reasoning=None, visual_only=False):
        choices = sorted(set(allowed).intersection(ACTIONS))
        if self._closed or self._job is not None or (not choices and not visual_only):
            return None
        if visual_only and visual_reasoning is None:
            return None
        context = context or {}
        settings = self.store.get_settings(self.owner)
        budget = context.get("llm_budget", settings["daily_llm_budget"])
        if not settings["enabled"] or type(budget) is not int or not 0 <= budget <= 24:
            return None
        batch = self.store.reserve(self.owner, min(settings["daily_llm_budget"], budget), self.min_interval,
                                   lease_seconds=self.timeout + 2,
                                   signal_kind="screen.changed" if visual_only else None)
        if batch is None:
            return None
        screen_events = [row for row in batch[1] if row["kind"] == "screen.changed"]
        if visual_reasoning is not None and screen_events:
            # Share the existing daily budget and lease. Other events stay pending for the chat model.
            batch = batch[0], screen_events, batch[2]
            self._job = asyncio.create_task(self._visual_decision(context, visual_reasoning))
        else:
            self._job = asyncio.create_task(self._decide(batch, choices, context))
        try:
            decision = await self._job
            if self._job.cancelling() or asyncio.current_task().cancelling():
                raise asyncio.CancelledError
            committed = self.store.settle(self.owner, batch, success=True, retry_delay=self.retry_delay,
                                          decision=decision)
            return decision if committed else None
        except asyncio.CancelledError:
            # The owner of the reservation can release it even if the child never started.
            interrupted = self._job.cancelling() or asyncio.current_task().cancelling()
            self.store.settle(self.owner, batch, success=None if interrupted else False, retry_delay=self.retry_delay)
            self.store.log_event(self.owner, "cognition.cancelled")
            raise
        except Exception as exc:
            self.store.settle(self.owner, batch, success=False, retry_delay=self.retry_delay)
            # Providers can include private request content and credentials in their errors.
            self.store.log_event(self.owner, "cognition.unavailable", data={"error_type": type(exc).__name__[:64]})
            return None
        finally:
            self._job = None

    async def _visual_decision(self, context, visual_reasoning):
        async with asyncio.timeout(self.timeout + 1) as deadline:
            intention = await visual_reasoning.deliberate(context)
        if deadline.expired():
            raise TimeoutError
        if intention and not asyncio.current_task().cancelling():
            self.store.log_event(self.owner, "cognition.visual_decision", data={"intention":intention})

    async def _decide(self, batch, choices, context):
        state = self.store.snapshot(self.owner)
        facts = [{"action": a["action"], "status": a["status"], "verified": a["verified"]}
                 for a in state["action_history"][:8]]
        signals = [{"event": s["kind"], "count": s["count"], "measurements": s["data"],
                    "age_seconds": max(0, round(self.clock() - s["at"]))} for s in batch[1]]
        request = {"allowed": choices, "activity": _measured({"activity": state["current_activity"]}).get("activity"),
                   "attention": state["attention_target"], "signals": signals,
                   "measured": _measured(context), "recent_actions": facts,
                   **self.store.model_context(self.owner)}
        async with asyncio.timeout(self.timeout) as deadline:
            raw = await self.provider(request)
        if deadline.expired():
            raise TimeoutError
        decision = Decision.model_validate(raw)
        if decision.action not in choices:
            raise ValueError("Action unavailable for this desktop")
        return decision

    async def cancel(self):
        if self._job is not None:
            self._job.cancel()
            await asyncio.gather(self._job, return_exceptions=True)

    async def close(self):
        self._closed = True
        await self.cancel()
