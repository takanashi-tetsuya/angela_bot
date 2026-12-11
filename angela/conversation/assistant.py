"""Turns: the owner's messages, turns resumed after a restart, and Angela's own background work."""
from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from angela.config import Config
from angela.domain import Action, Channel, Emotion, Image, Inbound, Reply
from angela.infra import clock
from angela.infra.slot import InferenceSlot
from angela.llm import LLM, ContextTooLarge, LLMError
from angela.memory import MemoryService
from angela.memory.notes import NotesStore
from angela.memory.writer import MemoryWriter
from angela.mind.store import MindStore
from angela.perception import ScreenReader, screen
from angela.persona.persona import Persona
from angela.sandbox.approvals import Approval
from angela.sandbox.service import Outcome, Sandbox
from angela.tools import ToolContext, ToolRegistry

from . import commands, prompt, safety
from .agent import RESPOND, AgentLoop, AgentResult, FinalTool
from .context import CURRENT, ContextManager
from .events import EventStore, Journal, Turn
from .history import History
from .notifier import Notifier
from .recall import recall

log = logging.getLogger(__name__)

EMPTY_REPLY = "ごめんね、うまく言葉にできなかった。もう一度話しかけてくれる？"
MODEL_DOWN_REPLY = "ごめん、今ちょっと考えがまとまらないみたい。少し時間をおいて、もう一度話しかけてね。"
TOO_LARGE_REPLY = ("ごめん、話が長すぎてモデルの枠（context_window）に収まらなかった。"
                   "設定の context_window と max_output_tokens を確認してくれる？")
BACKGROUND_HISTORY = 20


@dataclass(slots=True)
class Services:
    config: Config
    persona: Persona
    llm: LLM
    memory: MemoryService
    history: History
    mind: MindStore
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


class Assistant:
    def __init__(self, services: Services) -> None:
        self.s = services
        self.agent = AgentLoop(services.llm, services.tools, services.config.conversation.max_tool_steps)
        self.lock = asyncio.Lock()
        # Called after every owner turn that reached the owner (the Mind listens).
        self.turn_listeners: list[Callable[[], None]] = []
        self._current: str | None = None
        self._abandoned: set[str] = set()

    # ---- owner turns -------------------------------------------------
    def is_owner(self, platform: str, user_id: str) -> bool:
        if platform in ("desktop", "console"):
            return True
        return user_id in self.s.config.owner.ids.get(platform, [])

    async def handle(self, inbound: Inbound, channel: Channel) -> bool:
        """Answer one owner message. Returns False only when delivery failed."""
        platform = inbound.identity.platform
        text = inbound.text.strip()
        if not text and not inbound.images:
            return True
        self.s.notifier.observe(channel)
        async with self.lock:
            if safety.detect_sensitive_topic(platform, text, set(self.s.config.platforms.restricted)):
                await channel.send(safety.SENSITIVE_TOPIC_REPLY)
                return True
            if text.startswith("/"):
                await channel.send(await commands.run(self, text, platform))
                return True
            async with self.s.slot.owner_turn():
                await self._owner_turn(inbound, channel)
        self.s.writer.owner_said(text, platform)
        for listener in self.turn_listeners:
            listener()
        return True

    async def _owner_turn(self, inbound: Inbound, channel: Channel) -> None:
        platform = inbound.identity.platform
        text = inbound.text.strip()
        now = clock.utcnow()
        stamp = now.astimezone(self.s.config.owner.zone).strftime("%m-%d %H:%M")
        turn = self.s.events.start("owner", platform, {"text": text, "stamp": stamp, "images": len(inbound.images)})
        message_id = self.s.history.append("user", _history_text(inbound), platform, turn_id=turn.id)
        self._current = turn.id
        try:
            await channel.typing(True)
            reply, notices = await self._answer(turn, message_id, inbound.images)
        except asyncio.CancelledError:
            if turn.id in self._abandoned:
                self._abandoned.discard(turn.id)
                self.s.events.finish(turn.id, "cancelled")
            raise
        finally:
            self._current = None
            await channel.typing(False)
        try:
            await channel.present(reply)
            await channel.send(reply.text)
        except Exception:
            self.s.events.finish(turn.id, "failed")
            raise
        self.s.history.append("assistant", reply.text, platform, turn_id=turn.id)
        self.s.events.finish(turn.id, "completed")
        self._reported(notices)

    def abandon_current(self) -> None:
        """The owner moved on (e.g. started talking again on the desktop): the turn will not be resumed."""
        if self._current:
            self._abandoned.add(self._current)

    async def _answer(self, turn: Turn, message_id: int, images: tuple[Image, ...]) -> tuple[Reply, Notices]:
        config = self.s.config
        platform = turn.platform
        text = str(turn.request.get("text", ""))
        line = f"[{turn.request.get('stamp', '')} via {platform}] {text}"
        missing_images = int(turn.request.get("images") or 0) - len(images)
        if missing_images > 0:
            line += f"\n[{missing_images} image(s) were attached but are gone after a restart.]"
        recent = prompt.history_messages(self.s.history.rows_before(message_id, 6), config.owner.zone)
        memories = await recall(self.s.llm, self.s.memory, recent, text, limit=config.memory.recall_limit,
                                plan=config.memory.plan_recall)
        notes, hidden = self.s.notes.for_prompt(config.conversation.notes_tokens)
        notices = self.notices()
        now = clock.utcnow()

        def system(summary: str) -> str:
            return prompt.system_prompt(self.s.persona, prompt.TurnContext(
                now=now.astimezone(config.owner.zone), platform=platform, owner_name=config.owner.name,
                memories=tuple(memories), thoughts=tuple(self.s.mind.recent_thoughts(3)),
                tasks=tuple(task.describe(config.owner.zone) for task in self.s.mind.active_tasks()),
                screen=screen.context_line(self.s.mind, config, now), summary=summary, notes=tuple(notes),
                hidden_notes=hidden, notices=notices.lines))

        current = [{**prompt.user_message(line, images, vision=self.s.llm.supports_vision("chat")), CURRENT: True}]
        schemas = self.s.tools.schemas() + [RESPOND.schema]
        fit = functools.partial(self.s.context.fit, owner_message_id=message_id)
        try:
            messages = await self.s.context.build(system, current, schemas, before=message_id,
                                                  owner_message_id=message_id)
            result = await self.agent.run(messages, ToolContext(platform=platform, owner_request=text),
                                          journal=Journal(self.s.events, turn.id), fit=fit)
        except ContextTooLarge as exc:
            log.error("the prompt does not fit the chat model's window: %s", exc)
            return Reply(TOO_LARGE_REPLY, Emotion.SAD, Action.IDLE), Notices()
        except LLMError as exc:
            log.error("chat model unavailable: %s", exc)
            return Reply(MODEL_DOWN_REPLY, Emotion.SAD, Action.IDLE), Notices()
        reply = result.reply if result.reply.text else Reply(EMPTY_REPLY, Emotion.CONFUSED, Action.CONFUSED)
        if platform in config.platforms.reviewed:
            history = [{"role": m.role, "text": m.text} for m in self.s.history.recent(8)]
            if not await safety.outbound_allowed(self.s.llm, user_text=text, reply_text=reply.text, history=history):
                reply = Reply(safety.WITHHELD_REPLY, Emotion.NEUTRAL, Action.IDLE)
        return reply, notices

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
            message_id = self.s.history.owner_message_id(turn.id)
            if message_id is None:
                self.s.events.finish(turn.id, "failed")
                return True
            reply, notices = await self._answer(turn, message_id, ())
            platform = await self.s.notifier.deliver(reply, prefer=turn.platform)
            if not platform:
                return False
            self.s.history.append("assistant", reply.text, platform, turn_id=turn.id)
            self.s.events.finish(turn.id, "completed")
            self._reported(notices)
        log.info("resumed turn %s after a restart and delivered it via %s", turn.id, platform)
        return True

    # ---- Angela's own work -------------------------------------------
    async def background_turn(self, instruction: str, *, task_id: int | None = None,
                              final: FinalTool = RESPOND) -> AgentResult:
        """A turn nobody asked for right now (a due reminder, research, reflection), resumable by task."""
        config = self.s.config
        turn = self.s.events.running_for_task(task_id) if task_id is not None else None
        if turn is None:
            turn = self.s.events.start("background", "mind", {"instruction": instruction}, task_id=task_id)
        now = clock.utcnow()
        notes, hidden = self.s.notes.for_prompt(config.conversation.notes_tokens)
        context = prompt.TurnContext(now=now.astimezone(config.owner.zone), platform="background",
                                     owner_name=config.owner.name, thoughts=tuple(self.s.mind.recent_thoughts(5)),
                                     tasks=tuple(t.describe(config.owner.zone) for t in self.s.mind.active_tasks()),
                                     screen=screen.context_line(self.s.mind, config, now),
                                     summary=self.s.context.summary().text if self.s.context.summary() else "",
                                     notes=tuple(notes), hidden_notes=hidden)
        messages = [
            {"role": "system", "content": prompt.system_prompt(self.s.persona, context)},
            *prompt.history_messages(self.s.history.recent(BACKGROUND_HISTORY), config.owner.zone),
            {"role": "user", "content": "[SYSTEM, not from the owner] " + instruction, CURRENT: True},
        ]
        try:
            result = await self.agent.run(messages, ToolContext("background", owner_request="", background=True),
                                          final=final, journal=Journal(self.s.events, turn.id),
                                          fit=self.s.context.fit)
        except LLMError:
            self.s.events.finish(turn.id, "failed")
            raise
        self.s.events.finish(turn.id, "completed")
        return result

    async def deliver(self, reply: Reply, *, prefer: str | None = None) -> str | None:
        """Send a message Angela started herself. Returns the app it reached, or None."""
        async with self.lock:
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
        await self.s.writer.flush()


def _history_text(inbound: Inbound) -> str:
    text = inbound.text.strip()
    if inbound.images:
        text += f" [{len(inbound.images)} image(s)]"
    return text
