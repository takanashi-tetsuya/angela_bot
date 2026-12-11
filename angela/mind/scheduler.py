"""Angela's own clock: due reminders, scheduled research and periodic reflection."""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import TYPE_CHECKING

from angela.conversation import prompt
from angela.conversation.commands import mind_enabled
from angela.domain import Action, Emotion, Reply
from angela.infra import clock
from angela.llm import LLMError
from angela.perception import screen

from .store import ScheduledTask

if TYPE_CHECKING:
    from angela.conversation.assistant import Assistant

log = logging.getLogger(__name__)

MAX_SLEEP_SECONDS = 60
RECENT_CHAT_GRACE = timedelta(minutes=30)

REFLECTION_SCHEMA = {
    "type": "object",
    "properties": {
        "thought": {"type": "string", "description": "A short private note to yourself."},
        "message": {"type": "string", "description": "A message to send the owner now, or an empty string."},
    },
    "required": ["thought", "message"],
    "additionalProperties": False,
}

REFLECTION_TASK = """[SYSTEM, not from the owner] Time to reflect privately.
Look over the recent conversation, your earlier thoughts and the time of day. Write one short private thought
(in {language}): what you noticed, what you want to remember to follow up on, or how you feel.
Only if there is a natural, concrete reason to reach out now (a follow-up on something the owner mentioned, a
kind word at a fitting moment), also write the message you would send, in {language} and in your voice.
Otherwise leave `message` empty. Never invent shared events. Answer with JSON only."""


class Mind:
    def __init__(self, assistant: Assistant) -> None:
        self.assistant = assistant
        self.s = assistant.s
        self._wake = asyncio.Event()

    def poke(self) -> None:
        self._wake.set()

    async def run(self) -> None:
        now = clock.utcnow()
        self.s.mind.ensure_system_task("reflection", self.s.config.mind.reflection_minutes, now)
        self.s.mind.ensure_system_task("glance", self.s.config.perception.watch_minutes if self.s.screen else 0, now)
        while True:
            now = clock.utcnow()
            for task in self.s.mind.due_tasks(now):
                await self._run_task(task)
            next_due = self.s.mind.next_due_at()
            delay = MAX_SLEEP_SECONDS if next_due is None else (next_due - clock.utcnow()).total_seconds()
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), max(1.0, min(delay, MAX_SLEEP_SECONDS)))
            except TimeoutError:
                pass

    async def _run_task(self, task: ScheduledTask) -> None:
        now = clock.utcnow()
        try:
            if task.kind == "reminder":
                result = await self.assistant.proactive(
                    f"A reminder the owner asked for is due now: {task.text!r}. Remind them of it.",
                    fallback=task.text) or "undelivered"
            elif task.kind == "research":
                result = await self.assistant.proactive(
                    f"Scheduled research the owner asked for is due now: {task.text!r}. Research it with your "
                    "tools, then report what you found, briefly, with sources.",
                    fallback="") or "undelivered"
            elif task.kind == "glance":
                result = await self.glance()
            else:
                result = await self.reflect()
        except Exception as exc:  # noqa: BLE001 - one failed task must not stop the clock
            log.exception("task %s failed", task.id)
            result = f"error: {exc}"
        self.s.mind.finish_run(task, result[:500], now)

    async def glance(self) -> str:
        """Look at the screen once and keep a one- or two-sentence note; nothing is said to the owner."""
        if self.s.screen is None or not screen.watching(self.s.mind):
            return "skipped: not watching"
        now = clock.utcnow()
        if self.s.config.mind.is_quiet(now.astimezone(self.s.config.owner.zone).time()):
            return "skipped: quiet hours"
        try:
            note = await self.s.screen.describe(sentences=2)
        except (OSError, TimeoutError, LLMError) as exc:
            return f"error: {exc}"
        if note:
            screen.remember(self.s.mind, note, now)
        return "noted"

    async def reflect(self) -> str:
        if not mind_enabled(self.assistant):
            return "skipped: mind off"
        config = self.s.config
        now = clock.utcnow()
        context = prompt.TurnContext(now=now.astimezone(config.owner.zone), platform="reflection",
                                     owner_name=config.owner.name,
                                     thoughts=tuple(self.s.mind.recent_thoughts(5)),
                                     screen=screen.context_line(self.s.mind, config, now))
        language = self.s.persona.reply_language
        messages = [
            {"role": "system", "content": prompt.system_prompt(self.s.persona, context)},
            *prompt.history_messages(self.s.history.recent(20), config.owner.zone),
            {"role": "user", "content": REFLECTION_TASK.format(language=language)},
        ]
        try:
            data = await self.s.llm.complete_json("chat", messages, REFLECTION_SCHEMA, max_tokens=600)
        except (LLMError, ValueError) as exc:
            return f"error: {exc}"
        thought = str(data.get("thought") or "").strip()
        if thought:
            self.s.mind.add_thought(thought)
        message = str(data.get("message") or "").strip()
        if not message:
            return "thought"
        if not self.outreach_allowed(now):
            return "thought; message held by outreach limits"
        platform = await self.assistant.deliver(Reply(message, Emotion.SOFT, Action.SPEAK))
        if platform:
            self.s.mind.record_outreach(message, now)
            return f"thought; message sent via {platform}"
        return "thought; message undelivered"

    def outreach_allowed(self, now) -> bool:
        config = self.s.config.mind
        if config.is_quiet(now.astimezone(self.s.config.owner.zone).time()):
            return False
        if self.s.mind.outreach_since(now - timedelta(days=1)) >= config.max_daily_outreach:
            return False
        last = self.s.mind.last_outreach_at()
        if last and now - last < timedelta(minutes=config.outreach_cooldown_minutes):
            return False
        spoke = self.s.history.last_owner_message_at()
        return not (spoke and now - spoke < RECENT_CHAT_GRACE)
