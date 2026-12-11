"""Angela's own clock, running on the same agent core as owner turns.

The Mind runs due tasks (reminders, research, follow-ups, reflection, screen glances),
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
import json
import logging
from datetime import timedelta
from typing import TYPE_CHECKING

from angela.conversation.agent import END_WAKE, REFLECT
from angela.conversation.commands import mind_enabled
from angela.domain import Action, Emotion, Reply
from angela.infra import clock
from angela.infra.slot import Preempted
from angela.llm import LLMError
from angela.perception import screen
from angela.tools import ToolContext

from .store import ScheduledTask

if TYPE_CHECKING:
    from angela.conversation.assistant import Assistant
    from angela.conversation.events import Turn

log = logging.getLogger(__name__)


class TaskCancelled(Exception):
    """The task was cancelled while Angela was working on it."""

MAX_SLEEP_SECONDS = 60
RECENT_CHAT_GRACE = timedelta(minutes=30)
LAST_REFLECTION_KEY = "last_reflection_at"

FOLLOW_UP = """Revisit this open question: {goal!r}. Prior progress: {progress!r}.
Take one useful step. Finish with end_wake: checkpoint the facts and what remains, set next_minutes only for a
specific reason to revisit, and leave message empty unless there is something new worth sharing. Never send a guess."""
RESEARCH = ("Scheduled research the owner asked for is due now: {text!r}. Research it with your tools, then finish "
            "with `respond` and a brief report of what you found, with sources.")
REFLECTION = """Time to reflect privately ({reason}).
Look over the recent conversation, your notes, your earlier thoughts and the time of day. You may use tools: check
memories, update or add working notes (mark guesses as inferred), or look something up that the owner was curious about.
If an unanswered question has a concrete next step, schedule one text follow-up. Avoid duplicating active tasks.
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
        # Composition in progress, by task id, so cancelling the task stops it at once.
        self._jobs: dict[int, asyncio.Future] = {}
        self._cancelled: set[int] = set()
        assistant.turn_listeners.append(self.on_owner_turn)
        self.s.mind.cancel_listeners.append(self.on_cancel)

    def on_cancel(self, task_id: int) -> None:
        if job := self._jobs.get(task_id):
            self._cancelled.add(task_id)
            job.cancel()
        elif self.s.mind.task(task_id).status == "cancelled":
            self._drop(self.s.mind.task(task_id))

    async def _cancellable(self, task_id: int, awaitable):
        """Run the work on a task so that cancelling the task stops it; raises TaskCancelled then."""
        job = asyncio.ensure_future(awaitable)
        self._jobs[task_id] = job
        try:
            return await job
        except asyncio.CancelledError:
            if task_id in self._cancelled and job.cancelled():
                raise TaskCancelled(task_id) from None
            raise
        finally:
            self._jobs.pop(task_id, None)

    def _drop(self, task: ScheduledTask) -> None:
        """The task was cancelled while it ran: close its turn and send nothing."""
        self._cancelled.discard(task.id)
        if self.s.mind.task(task.id).status == "paused":
            return  # resume from this turn's tool journal
        if turn := self.s.events.running_for_task(task.id):
            self.s.events.finish(turn.id, "cancelled")
        log.info("task %s was cancelled while it ran; nothing was sent", task.id)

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
        started = self.s.mind.start(task, now)
        if started is None:
            log.info("task %s is no longer due (cancelled or already taken); skipped", task.id)
            return
        task = started
        self._cancelled.discard(task.id)
        try:
            if task.kind == "text":
                if not mind_enabled(self.assistant):
                    self.s.mind.requeue(task, now + timedelta(minutes=5))
                    return
                await self._cancellable(task.id, self._follow_up(task))
                return
            if task.kind in ("reminder", "research", "public_search", "weather"):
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
        except TaskCancelled:
            self._drop(task)
            return
        except Exception as exc:  # noqa: BLE001 - one failed task must not stop the clock
            log.exception("task %s failed", task.id)
            if task.created_by != "system":
                self.s.mind.retry(task, str(exc), clock.utcnow())
                return
            result = f"error: {exc}"
        self.s.mind.complete(task, result, clock.utcnow())

    async def _follow_up(self, task: ScheduledTask) -> None:
        instruction = FOLLOW_UP.format(goal=task.text, progress=task.checkpoint)
        async with self.s.slot.background_job():
            result = await self.assistant.background_turn(instruction, task_id=task.id, final=END_WAKE)
        if not self.s.mind.is_running(task.id):
            return
        progress = str(result.final.get("checkpoint") or result.text or "").strip()
        if not progress:
            raise ValueError("missing follow-up checkpoint")
        minutes = int(result.final.get("next_minutes") or 0)
        now = clock.utcnow()
        revisit = now + timedelta(minutes=max(5, min(10080, minutes))) if minutes > 0 else None
        message = result.outreach
        status = "progress saved"
        if message and mind_enabled(self.assistant):
            status += await self._reach_out(message)
        self.s.mind.complete(task, status, now, checkpoint=progress, revisit=revisit)

    async def _message_task(self, task: ScheduledTask) -> None:
        """Keep the same draft across delivery retries."""
        draft = task.draft
        if not draft:
            draft = await self._cancellable(task.id, self._compose(task))
            if not draft:
                raise ValueError("no result")
            if not self.s.mind.save_draft(task.id, draft):
                self._drop(task)
                return
        emotion, action = (Emotion.NEUTRAL, Action.REMIND) if task.kind == "reminder" else (Emotion.HAPPY, Action.SPEAK)
        voice = None
        if task.kind == "research" and self.assistant.voices:
            voice = self.assistant.voices.select(self.s.events.task_final(task.id))
        platform = await self.assistant.deliver(Reply(draft, emotion, action, voice), task_id=task.id)
        now = clock.utcnow()
        if platform:
            self.s.mind.complete(task, f"delivered via {platform}", now, checkpoint=draft)
        else:
            outcome = self.s.mind.retry(task, "no app could reach the owner", now)
            log.warning("task %s not delivered; now %s", task.id, outcome)

    async def _compose(self, task: ScheduledTask) -> str:
        if task.kind == "reminder":
            return task.text
        async with self.s.slot.background_job():
            if task.kind == "research":
                result = await self.assistant.background_turn(RESEARCH.format(text=task.text), task_id=task.id)
                return result.reply.text
            tool, key = ("web_search", "query") if task.kind == "public_search" else ("get_weather", "location")
            answer = await self.s.tools.call(tool, {key: task.text}, ToolContext("background", "", background=True))
            if answer.content.startswith("error:"):
                raise ValueError(answer.content)
            if answer.content == "no results":
                return f"{task.text} の検索結果はなかったよ。"
            data = json.loads(answer.content)
            if task.kind == "public_search":
                return "\n\n".join(f"{r['title']}\n{r['excerpt'][:200]}\n{r['url']}" for r in data[:3])
            current = data["now"]
            lines = [f"{data['place']} · {current['weather']} · {current['temperature_c']} °C"]
            lines.extend(f"{d['date']}  {d['min_c']}–{d['max_c']} °C  降水確率 {d['rain_chance']}%" for d in data["days"])
            return "\n".join([*lines, "Open-Meteo · https://open-meteo.com/"])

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

    async def reflect(self, task: ScheduledTask | None = None) -> tuple[str, Reply | None]:
        """Run a reflection turn. Returns the result line and a message for the owner, if any."""
        if not mind_enabled(self.assistant):
            return "skipped: mind off", None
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
            return f"error: {exc}", None
        self.s.mind.set_setting(LAST_REFLECTION_KEY, clock.iso(now))
        thought = str(result.final.get("thought") or result.text or "").strip()
        if thought:
            self.s.mind.add_thought(thought)
        return "thought", result.outreach

    async def _reach_out(self, message: Reply) -> str:
        now = clock.utcnow()
        if not mind_enabled(self.assistant) or not self.outreach_allowed(now):
            return "; message held by outreach limits"
        platform = await self.assistant.deliver(message)
        if platform:
            self.s.mind.record_outreach(message.text, now)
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
