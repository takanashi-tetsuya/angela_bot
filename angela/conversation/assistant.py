"""Turns: the owner's messages, turns resumed after a restart, and Angela's own background work."""
from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from angela.config import Config
from angela.domain import Action, Channel, Emotion, Image, Inbound, Reply, VoiceOptions
from angela.infra import clock
from angela.infra.slot import InferenceSlot
from angela.llm import LLM, ContextTooLarge, LLMError
from angela.memory import MemoryItem, MemoryService
from angela.memory.notes import NotesStore
from angela.memory.writer import MemoryWriter
from angela.mind.psychology import FEELING, RELATIONSHIP, Psychology
from angela.mind.store import MindStore
from angela.perception import ScreenReader, screen
from angela.persona.persona import Persona
from angela.sandbox.approvals import Approval
from angela.sandbox.service import Outcome, Sandbox
from angela.tools import ToolContext, ToolRegistry

from . import commands, prompt, safety
from .agent import RESPOND, AgentLoop, AgentResult, FinalTool
from .context import ContextManager
from .events import EventStore, Journal, Turn
from .history import History
from .notifier import Notifier
from .recall import RECALL_TOOLS, SKIP_RECALL, recall

log = logging.getLogger(__name__)

EMPTY_REPLY = "ごめんね、うまく言葉にできなかった。もう一度話しかけてくれる？"
MODEL_DOWN_REPLY = "ごめん、今ちょっと考えがまとまらないみたい。少し時間をおいて、もう一度話しかけてね。"
TOO_LARGE_REPLY = ("ごめん、話が長すぎてモデルの枠（context_window）に収まらなかった。"
                   "設定の context_window と max_output_tokens を確認してくれる？")


@dataclass(slots=True)
class Services:
    config: Config
    persona: Persona
    llm: LLM
    memory: MemoryService
    history: History
    mind: MindStore
    psychology: Psychology | None
    tools: ToolRegistry
    notifier: Notifier
    events: EventStore
    context: ContextManager
    notes: NotesStore
    writer: MemoryWriter
    slot: InferenceSlot
    sandbox: Sandbox | None = None
    screen: ScreenReader | None = None


@dataclass(frozen=True, slots=True)
class Notices:
    lines: tuple[str, ...] = ()
    task_ids: tuple[int, ...] = ()
    turn_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Answer:
    reply: Reply
    notices: Notices = Notices()
    # Only a successful model reply carries a reaction. Errors and withheld replies never do.
    fields: dict | None = None


class Assistant:
    def __init__(self, services: Services) -> None:
        self.s = services
        self.system = prompt.system_prompt(services.persona, services.config.owner.name)
        self.agent = AgentLoop(services.llm, services.tools, services.config.conversation.max_tool_steps)
        self.respond = RESPOND.optional(feeling=FEELING, **RELATIONSHIP) if services.psychology else RESPOND
        self.voices: VoiceOptions | None = None
        self.lock = asyncio.Lock()
        # Called after every owner turn that reached the owner (the Mind listens).
        self.turn_listeners: list[Callable[[], None]] = []
        self._current: str | None = None
        self._abandoned: set[str] = set()

    # ---- owner turns -------------------------------------------------
    def is_owner(self, platform: str, user_id: str) -> bool:
        if platform in ("desktop", "console"):
            return True
        return bool(user_id.strip()) and user_id in self.s.config.owner.ids.get(platform, [])

    async def handle(self, inbound: Inbound, channel: Channel) -> bool:
        """Ignore unrelated senders and repeated events before running any command or tool."""
        platform = inbound.identity.platform
        text = inbound.text.strip()
        if not self.is_owner(platform, inbound.identity.user_id) or (not text and not inbound.images):
            return True
        self.s.notifier.observe(channel)
        async with self.lock:
            if any(self.s.history.seen(platform, event) for event in inbound.event_ids):
                return True
            if safety.detect_sensitive_topic(platform, text, set(self.s.config.platforms.restricted)):
                self.s.history.accept(platform, inbound.event_ids)
                await channel.send(safety.SENSITIVE_TOPIC_REPLY)
                return True
            if text.startswith("/"):
                self.s.history.accept(platform, inbound.event_ids)
                await channel.send(await commands.run(self, text, platform))
                return True
            async with self.s.slot.owner_turn():
                await self._owner_turn(inbound, channel)
        return True

    async def _owner_turn(self, inbound: Inbound, channel: Channel) -> None:
        platform = inbound.identity.platform
        text = inbound.text.strip()
        now = clock.utcnow()
        stamp = now.astimezone(self.s.config.owner.zone).strftime("%m-%d %H:%M")
        with self.s.history.db.transaction():
            self.s.history.accept(platform, inbound.event_ids)
            turn = self.s.events.start("owner", platform, {"text": text, "stamp": stamp, "images": len(inbound.images)})
            message_id = self.s.history.append("user", _history_text(inbound), platform, turn_id=turn.id, at=now)
        self._current = turn.id
        try:
            await channel.typing(True)
            answer = await self._answer(turn, message_id, inbound.images, channel)
        except asyncio.CancelledError:
            if turn.id in self._abandoned:
                self._abandoned.discard(turn.id)
                self.s.events.finish(turn.id, "cancelled")
            raise
        finally:
            self._current = None
            await channel.typing(False)
        try:
            if answer.reply.text:
                await channel.present(answer.reply)
                await channel.send(answer.reply.text)
        except Exception:
            self.s.events.finish(turn.id, "failed")
            raise
        self._finish_owner(turn, message_id, platform, answer)

    def _finish_owner(self, turn: Turn, message_id: int, platform: str, answer: Answer) -> None:
        reply = answer.reply
        text = str(turn.request.get("text", ""))
        with self.s.history.db.transaction():
            if reply.text:
                self.s.history.append("assistant", reply.text, platform, turn_id=turn.id)
                self._reported(answer.notices)
            if self.s.psychology and answer.fields is not None:
                self.s.psychology.owner_turn(clock.utcnow(), message_id, text, reply.emotion, answer.fields)
            self.s.events.finish(turn.id, "completed")
            self.s.writer.owner_said(text, turn.platform, message_id=message_id)
        for listener in self.turn_listeners:
            listener()

    def abandon_current(self) -> None:
        """The owner moved on (e.g. started talking again on the desktop): the turn will not be resumed."""
        if self._current:
            self._abandoned.add(self._current)

    def _tasks(self, current: int | None = None) -> tuple[str, ...]:
        """Keep the nearest intentions visible. The current job already has its full instructions."""
        zone = self.s.config.owner.zone
        lines = []
        intentions = 0
        for task in self.s.mind.active_tasks():
            if task.id == current:
                continue
            if self.s.psychology and task.kind == "text":
                intentions += 1
                if intentions <= 2:
                    lines.append(task.intention(zone))
            else:
                lines.append(task.describe(zone))
        if intentions > 2:
            lines.append(f"{intentions - 2} more intentions available via list_tasks.")
        return tuple(lines)

    def _turn_context(self, platform: str, *, task_id: int | None = None, skip: bool = False,
                      memories: tuple[MemoryItem, ...] = (), notices: tuple[str, ...] = ()) -> prompt.TurnContext:
        """Take one snapshot. Every step of this turn reuses it, including after tool calls."""
        config = self.s.config
        now = clock.utcnow()
        notes, hidden = ([], 0) if skip else self.s.notes.for_prompt(config.conversation.notes_tokens)
        return prompt.TurnContext(
            now=now.astimezone(config.owner.zone), platform=platform,
            psychology=self.s.psychology.prompt(now) if self.s.psychology and not skip else "",
            thoughts=tuple(self.s.mind.recent_thoughts(5 if platform == "background" else 3)),
            tasks=self._tasks(task_id), screen=screen.context_line(self.s.mind, config, now),
            notes=tuple(notes), hidden_notes=hidden, memories=memories, notices=notices,
        )

    async def _answer(self, turn: Turn, message_id: int, images: tuple[Image, ...],
                      channel: Channel | None = None) -> Answer:
        config = self.s.config
        platform = turn.platform
        text = str(turn.request.get("text", ""))
        line = prompt.owner_line(turn.request.get("stamp", ""), platform, text)
        missing_images = int(turn.request.get("images") or 0) - len(images)
        if missing_images > 0:
            line += f"\n[{missing_images} image(s) were attached but are gone after a restart.]"
        skip = SKIP_RECALL.search(text) is not None
        memories = []
        if not skip:
            recent = [prompt.history_message(m, config.owner.zone) for m in self.s.history.rows_before(message_id, 6)]
            memories = await recall(self.s.llm, self.s.memory, recent, text, limit=config.memory.recall_limit,
                                    plan=config.memory.plan_recall)
        notices = self.notices()
        live = self._turn_context(platform, skip=skip, memories=tuple(memories), notices=notices.lines)
        current = prompt.turn_message(line, live, images, vision=self.s.llm.supports_vision("chat"))

        async def send(progress: Reply) -> str:
            if not progress.text or self.s.history.sent(turn.id, progress.text):
                return "skipped: empty or already sent"
            if not await self._allowed(platform, text, progress.text):
                return "withheld by platform review"
            if channel:
                if progress.voice:
                    await channel.present(progress)
                await channel.send(progress.text)
                target = platform
            else:
                target = await self.s.notifier.deliver(progress, prefer=platform)
                if not target:
                    return "delivery failed"
            self.s.history.append("assistant", progress.text, target, turn_id=turn.id)
            return "sent"

        context = ToolContext(platform, text, send=send, message_id=message_id,
                              voices=self.voices if platform == "desktop" else None,
                              blocked=RECALL_TOOLS if skip else frozenset())
        final = RESPOND if skip else self.respond
        schemas = self.agent.schemas(context, final)
        fit = functools.partial(self.s.context.fit, owner_message_id=message_id)
        try:
            messages = await self.s.context.build(self.system, current, schemas, before=message_id,
                                                  owner_message_id=message_id)
            result = await self.agent.run(messages, context, final=final,
                                          journal=Journal(self.s.events, turn.id), fit=fit)
        except ContextTooLarge as exc:
            log.error("the prompt does not fit the chat model's window: %s", exc)
            return Answer(Reply(TOO_LARGE_REPLY, Emotion.SAD, Action.IDLE))
        except LLMError as exc:
            log.error("chat model unavailable: %s", exc)
            return Answer(Reply(MODEL_DOWN_REPLY, Emotion.SAD, Action.IDLE))
        reply = result.reply
        if result.silent or self.s.history.sent(turn.id, reply.text):
            # Progress sent earlier is one conversation, even when no final bubble is needed.
            return Answer(Reply(""), fields={} if self.s.history.sent(turn.id) else None)
        if not reply.text:
            return Answer(Reply(EMPTY_REPLY, Emotion.CONFUSED, Action.CONFUSED))
        if not await self._allowed(platform, text, reply.text):
            return Answer(Reply(safety.WITHHELD_REPLY, Emotion.NEUTRAL, Action.IDLE))
        return Answer(reply, notices, {} if skip else result.final)

    async def _allowed(self, platform: str, text: str, reply: str) -> bool:
        if platform not in self.s.config.platforms.reviewed:
            return True
        history = [{"role": m.role, "text": m.text} for m in self.s.history.recent(8)]
        return await safety.outbound_allowed(self.s.llm, user_text=text, reply_text=reply, history=history)

    # ---- what the owner still has to hear --------------------------------
    def notices(self) -> Notices:
        zone = self.s.config.owner.zone
        lines: list[str] = []
        tasks = self.s.mind.unreported_failures()
        for task in tasks:
            if task.last_result == "missed":
                lines.append(f"Your repeating {task.kind} #{task.id} ({task.text!r}) missed one time because no app "
                             f"could reach the owner. It continues as scheduled.")
            else:
                lines.append(f"The {task.kind} #{task.id} ({task.text!r}) could not be delivered for a whole day "
                             f"and was given up.")
        turns = self.s.events.unreported()
        for turn in turns:
            when = turn.started_at.astimezone(zone).strftime("%m-%d %H:%M")
            line = (f"Your answer to the owner's message from {when} ({str(turn.request.get('text', ''))[:160]!r}) "
                    "was cut off by a restart and never sent.")
            if actions := self.s.events.interrupted_actions(turn.id):
                line += f" These actions had started and may or may not have run: {', '.join(actions)}."
            lines.append(line + " Ask whether they still want it.")
        return Notices(tuple(lines), tuple(task.id for task in tasks), tuple(turn.id for turn in turns))

    def _reported(self, notices: Notices) -> None:
        self.s.mind.mark_reported(list(notices.task_ids))
        self.s.events.mark_reported(list(notices.turn_ids))

    # ---- turns cut off by a restart ----------------------------------
    def resumable_turns(self, now: datetime) -> list[Turn]:
        """Recent owner turns are resumed; older ones are marked interrupted, to be mentioned next time."""
        window = timedelta(minutes=self.s.config.conversation.resume_minutes)
        resumable = []
        for turn in self.s.events.running("owner"):
            if turn.id == self._current:
                continue
            if now - turn.started_at <= window:
                resumable.append(turn)
            else:
                self.s.events.finish(turn.id, "interrupted", reported=False)
        return resumable

    async def resume(self, turn: Turn) -> bool:
        """Finish an owner turn from its recorded steps and deliver the reply. False if no app could take it."""
        if not self.s.notifier.candidates():
            return False
        async with self.lock, self.s.slot.owner_turn():
            if self.s.events.turn(turn.id).status != "running":
                return True
            message_id = self.s.history.owner_message_id(turn.id)
            if message_id is None:
                self.s.events.finish(turn.id, "failed")
                return True
            answer = await self._answer(turn, message_id, ())
            platform = turn.platform
            if answer.reply.text:
                platform = await self.s.notifier.deliver(answer.reply, prefer=turn.platform)
                if not platform:
                    return False
            self._finish_owner(turn, message_id, platform, answer)
        log.info("resumed turn %s after a restart and delivered it via %s", turn.id, platform)
        return True

    # ---- Angela's own work -------------------------------------------
    async def background_turn(self, instruction: str, *, task_id: int | None = None,
                              final: FinalTool = RESPOND) -> AgentResult:
        """A turn nobody asked for right now (a due reminder, research, reflection), resumable by task."""
        turn = self.s.events.running_for_task(task_id) if task_id is not None else None
        if turn is None:
            turn = self.s.events.start("background", "mind", {"instruction": instruction}, task_id=task_id)
        live = self._turn_context("background", task_id=task_id)
        messages = [
            *self.s.context.conversation(self.system, background=True),
            prompt.turn_message("[SYSTEM, not from the owner] " + instruction, live),
        ]
        progress_key = {"reflect": "thought", "end_wake": "checkpoint"}.get(final.name)
        if self.s.psychology and progress_key:
            final = final.optional(feeling=FEELING)
        try:
            context = ToolContext("background", owner_request="", background=True, voices=self.voices)
            result = await self.agent.run(messages, context,
                                          final=final, journal=Journal(self.s.events, turn.id),
                                          fit=self.s.context.fit)
        except LLMError:
            self.s.events.finish(turn.id, "failed")
            raise
        with self.s.history.db.transaction():
            if self.s.psychology and progress_key and str(result.final.get(progress_key) or "").strip():
                self.s.psychology.reflect(clock.utcnow(), result.final.get("feeling"))
            self.s.events.finish(turn.id, "completed")
        return result

    async def deliver(self, reply: Reply, *, prefer: str | None = None, task_id: int | None = None) -> str | None:
        """Send a message Angela started herself. Returns the app it reached, or None."""
        async with self.lock:
            if task_id is not None and not self.s.mind.is_running(task_id):
                return None
            platform = await self.s.notifier.deliver(reply, prefer=prefer)
            if platform:
                self.s.history.append("assistant", reply.text, platform)
            else:
                log.warning("no app could deliver a message from Angela")
            return platform

    # ---- sandbox approvals -------------------------------------------
    async def decide_approval(self, approval_id: str, approved: bool) -> tuple[Approval, Outcome] | None:
        if self.s.sandbox is None:
            return None
        decided = await self.s.sandbox.decide(approval_id, approved)
        if decided is not None:
            approval, outcome = decided
            note = f"[{approval.tool} {approval.id} {'approved' if approved else 'denied'} by the owner: {outcome.status}]\n"
            self.s.history.append("assistant", note + outcome.output[:2000], "system")
        return decided

    async def close(self) -> None:
        route = self.s.config.models.chain("memory")[0]
        await self.s.writer.flush(timeout=max(30, route.timeout_seconds))


def _history_text(inbound: Inbound) -> str:
    text = inbound.text.strip()
    if inbound.images:
        text += f" [{len(inbound.images)} image(s)]"
    return text
