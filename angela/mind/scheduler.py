"""Angela's own clock, running on the same agent core as owner turns.

The Mind runs due tasks (reminders, research, reflection, screen glances),
resumes owner turns cut off by a restart, and reflects once the owner has gone
quiet after talking. Every model call it makes is background work: it waits
while the owner is talking and gives way when the owner starts, then picks up
where it stopped from the event store.

A reminder or research task is finished only when its message reached the
owner. Until then it waits and retries (1, 5, 15, 60 minutes, then hourly)
for up to a day, keeping the composed message so the work is not redone.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import TYPE_CHECKING

from angela.conversation.agent import REFLECT
from angela.conversation.commands import mind_enabled
from angela.domain import Action, Emotion, Reply
from angela.infra import clock
from angela.infra.slot import Preempted
from angela.llm import LLMError
from angela.perception import screen

from .store import ScheduledTask

if TYPE_CHECKING:
    from angela.conversation.assistant import Assistant
    from angela.conversation.events import Turn

log = logging.getLogger(__name__)

MAX_SLEEP_SECONDS = 60
RECENT_CHAT_GRACE = timedelta(minutes=30)
LAST_REFLECTION_KEY = "last_reflection_at"

REMINDER = ("A reminder the owner asked for is due now: {text!r}. Write the message that reminds them of it, "
            "in your voice, and finish with `respond`.")
RESEARCH = ("Scheduled research the owner asked for is due now: {text!r}. Research it with your tools, then finish "
            "with `respond` and a brief report of what you found, with sources.")
REFLECTION = """Time to reflect privately ({reason}).
Look over the recent conversation, your notes, your earlier thoughts and the time of day. You may use tools: check
memories, update or add working notes (mark guesses as inferred), or look something up that the owner was curious about.
Then call `reflect` with one short private thought (in {language}): what you noticed, what to follow up on, or how you feel.
Only if there is a natural, concrete reason to reach out now (a follow-up on something the owner mentioned, a kind word
at a fitting moment), also write the message you would send, in {language} and in your voice; otherwise leave `message`
empty. Never invent shared events."""


class Mind:
    def __init__(self, assistant: Assistant) -> None:
        self.assistant = assistant
        self.s = assistant.s
        self._wake = asyncio.Event()
        self._resume: list[Turn] = []
        assistant.turn_listeners.append(self.on_owner_turn)

    def poke(self) -> None:
        self._wake.set()

    # ---- triggers ----------------------------------------------------------
    def on_owner_turn(self) -> None:
        """After the owner talks, reflect once they have been quiet for a while (or at the regular time)."""
        idle = self.s.config.mind.idle_minutes
        task = self.s.mind.system_task("reflection")
        if not idle or task is None or task.status == "running":
            return
        now = clock.utcnow()
        last = self._last_reflection() or now
        regular = last + timedelta(minutes=self.s.config.mind.reflection_minutes)
        self.s.mind.move(task.id, min(regular, now + timedelta(minutes=idle)))
        self.poke()

    def _last_reflection(self):
        raw = self.s.mind.setting(LAST_REFLECTION_KEY)
        return clock.parse(raw) if raw else None

    # ---- loop ----------------------------------------------------------------
    async def run(self) -> None:
        now = clock.utcnow()
        recovered = self.s.mind.recover()
        if recovered:
            log.info("%d task(s) were running when Angela stopped; they run again", recovered)
        self._resume = self.assistant.resumable_turns(now)
        self.s.mind.ensure_system_task("reflection", self.s.config.mind.reflection_minutes, now)
        self.s.mind.ensure_system_task("glance", self.s.config.perception.watch_minutes if self.s.screen else 0, now)
        while True:
            await self.step()
            next_due = self.s.mind.next_due_at()
            delay = MAX_SLEEP_SECONDS if next_due is None else (next_due - clock.utcnow()).total_seconds()
            if self._resume:
                delay = min(delay, 5)
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), max(1.0, min(delay, MAX_SLEEP_SECONDS)))
            except TimeoutError:
                pass

    async def step(self) -> None:
        """One pass: resume cut-off owner turns, then run every due task."""
        await self._resume_turns()
        for task in self.s.mind.due_tasks(clock.utcnow()):
            if self.s.slot.owner_active:
                await self.s.slot.wait_for_owner()
            await self.run_task(task)

    async def _resume_turns(self) -> None:
        if not self._resume:
            return
        window = timedelta(minutes=self.s.config.conversation.resume_minutes)
        still: list[Turn] = []
        for turn in self._resume:
            try:
                done = await self.assistant.resume(turn)
            except Exception:  # noqa: BLE001
                log.exception("could not resume turn %s", turn.id)
                done = False
            if done:
                continue
            if clock.utcnow() - turn.started_at > window:
                self.s.events.finish(turn.id, "interrupted", reported=False)
            else:
                still.append(turn)
        self._resume = still

    async def run_task(self, task: ScheduledTask) -> None:
        now = clock.utcnow()
        task = self.s.mind.start(task, now)
        try:
            if task.kind in ("reminder", "research"):
                await self._message_task(task)
                return
            if task.kind == "glance":
                async with self.s.slot.background_job():
                    result = await self.glance()
            else:
                async with self.s.slot.background_job():
                    result, message = await self.reflect(task)
                if message:  # sent outside the preemptible part, so it can never go out twice
                    result += await self._reach_out(message)
        except Preempted:
            log.info("task %s gave way to the owner; it continues afterwards", task.id)
            self.s.mind.requeue(task, clock.utcnow())
            return
        except Exception as exc:  # noqa: BLE001 - one failed task must not stop the clock
            log.exception("task %s failed", task.id)
            result = f"error: {exc}"
        self.s.mind.complete(task, result, clock.utcnow())

    async def _message_task(self, task: ScheduledTask) -> None:
        """Compose (once) and deliver a reminder or research report; finished only when it arrived."""
        draft = task.draft
        if not draft:
            instruction = (REMINDER if task.kind == "reminder" else RESEARCH).format(text=task.text)
            try:
                async with self.s.slot.background_job():
                    result = await self.assistant.background_turn(instruction, task_id=task.id)
                draft = result.reply.text
            except Preempted:
                log.info("task %s gave way to the owner; it continues afterwards", task.id)
                self.s.mind.requeue(task, clock.utcnow())
                return
            except (LLMError, Exception) as exc:  # noqa: BLE001
                if task.kind == "research":
                    outcome = self.s.mind.retry(task, f"could not research: {exc}", clock.utcnow())
                    log.warning("research task %s failed (%s): %s", task.id, outcome, exc)
                    return
                log.warning("reminder %s: model unavailable, sending its text: %s", task.id, exc)
                draft = ""
            draft = draft or (task.text if task.kind == "reminder" else "")
            if not draft:
                self.s.mind.retry(task, "the model wrote nothing", clock.utcnow())
                return
            self.s.mind.save_draft(task.id, draft)
        emotion, action = (Emotion.NEUTRAL, Action.REMIND) if task.kind == "reminder" else (Emotion.HAPPY, Action.SPEAK)
        platform = await self.assistant.deliver(Reply(draft, emotion, action))
        now = clock.utcnow()
        if platform:
            self.s.mind.complete(task, f"delivered via {platform}", now)
        else:
            outcome = self.s.mind.retry(task, "no app could reach the owner", now)
            log.warning("task %s not delivered; now %s", task.id, outcome)

    # ---- system work ------------------------------------------------------------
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

    async def reflect(self, task: ScheduledTask | None = None) -> tuple[str, str]:
        """Run a reflection turn. Returns the result line and a message for the owner, if any."""
        if not mind_enabled(self.assistant):
            return "skipped: mind off", ""
        now = clock.utcnow()
        last = self._last_reflection()
        spoke = self.s.history.last_owner_message_at()
        reason = ("the owner has been quiet for a while after talking" if spoke and (not last or spoke > last)
                  else "regular check-in")
        instruction = REFLECTION.format(reason=reason, language=self.s.persona.reply_language)
        try:
            result = await self.assistant.background_turn(instruction, task_id=task.id if task else None,
                                                          final=REFLECT)
        except LLMError as exc:
            return f"error: {exc}", ""
        self.s.mind.set_setting(LAST_REFLECTION_KEY, clock.iso(now))
        thought = str(result.final.get("thought") or result.text or "").strip()
        if thought:
            self.s.mind.add_thought(thought)
        return "thought", str(result.final.get("message") or "").strip()

    async def _reach_out(self, message: str) -> str:
        now = clock.utcnow()
        if not self.outreach_allowed(now):
            return "; message held by outreach limits"
        platform = await self.assistant.deliver(Reply(message, Emotion.SOFT, Action.SPEAK))
        if platform:
            self.s.mind.record_outreach(message, now)
            return f"; message sent via {platform}"
        return "; message undelivered"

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
