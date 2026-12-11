"""One owner turn, from an inbound message to a delivered reply."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from angela.config import Config
from angela.domain import Action, Channel, Emotion, Inbound, Reply
from angela.infra import clock
from angela.llm import LLM, LLMError
from angela.memory import MemoryItem, MemoryService
from angela.mind.store import MindStore
from angela.perception import ScreenReader, screen
from angela.persona.persona import Persona
from angela.sandbox.approvals import Approval
from angela.sandbox.service import Outcome, Sandbox
from angela.tools import ToolContext, ToolRegistry

from . import commands, prompt, safety
from .agent import AgentLoop
from .history import History
from .notifier import Notifier

log = logging.getLogger(__name__)

EMPTY_REPLY = "ごめんね、うまく言葉にできなかった。もう一度話しかけてくれる？"
MODEL_DOWN_REPLY = "ごめん、今ちょっと考えがまとまらないみたい。少し時間をおいて、もう一度話しかけてね。"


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
    sandbox: Sandbox | None = None
    screen: ScreenReader | None = None


class Assistant:
    def __init__(self, services: Services) -> None:
        self.s = services
        self.agent = AgentLoop(services.llm, services.tools, services.config.conversation.max_tool_steps)
        self.lock = asyncio.Lock()
        self._background: set[asyncio.Task] = set()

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
            try:
                reply = await self._answer(inbound, channel)
            finally:
                await channel.typing(False)
            await channel.present(reply)
            await channel.send(reply.text)
            self.s.history.append("user", _history_text(inbound), platform)
            self.s.history.append("assistant", reply.text, platform)
        self._spawn(self._ingest(text, reply.text))
        return True

    async def _answer(self, inbound: Inbound, channel: Channel) -> Reply:
        config = self.s.config
        platform = inbound.identity.platform
        text = inbound.text.strip()
        await channel.typing(True)
        memories = await self._recall(text)
        recent = self.s.history.recent(config.conversation.history_messages)
        now = clock.utcnow()
        context = prompt.TurnContext(
            now=now.astimezone(config.owner.zone), platform=platform, owner_name=config.owner.name,
            memories=tuple(memories), thoughts=tuple(self.s.mind.recent_thoughts(3)),
            tasks=tuple(task.describe(config.owner.zone) for task in self.s.mind.active_tasks()),
            screen=screen.context_line(self.s.mind, config, now))
        stamp = now.astimezone(config.owner.zone).strftime("%m-%d %H:%M")
        messages = [
            {"role": "system", "content": prompt.system_prompt(self.s.persona, context)},
            *prompt.history_messages(recent, config.owner.zone),
            prompt.user_message(f"[{stamp} via {platform}] {text}", inbound.images,
                                vision=self.s.llm.supports_vision("chat")),
        ]
        try:
            result = await self.agent.run(messages, ToolContext(platform=platform, owner_request=text))
        except LLMError as exc:
            log.error("chat model unavailable: %s", exc)
            return Reply(MODEL_DOWN_REPLY, Emotion.SAD, Action.IDLE)
        reply = result.reply if result.reply.text else Reply(EMPTY_REPLY, Emotion.CONFUSED, Action.CONFUSED)
        if platform in config.platforms.reviewed:
            history = [{"role": m.role, "text": m.text} for m in recent[-8:]]
            if not await safety.outbound_allowed(self.s.llm, user_text=text, reply_text=reply.text, history=history):
                reply = Reply(safety.WITHHELD_REPLY, Emotion.NEUTRAL, Action.IDLE)
        return reply

    async def _recall(self, text: str) -> list[MemoryItem]:
        limit = self.s.config.memory.recall_limit
        if not limit or not text:
            return []
        try:
            return await self.s.memory.search(text, limit)
        except Exception as exc:  # noqa: BLE001 - chat goes on without memories
            log.warning("memory search failed: %s", exc)
            return []

    async def _ingest(self, user_text: str, reply_text: str) -> None:
        try:
            await self.s.memory.ingest([{"role": "user", "content": user_text},
                                        {"role": "assistant", "content": reply_text}])
        except Exception as exc:  # noqa: BLE001
            log.warning("memory ingest failed: %s", exc)

    # ---- Angela speaking first ----------------------------------------
    async def proactive(self, instruction: str, *, fallback: str = "") -> str | None:
        """Run a background turn from an instruction and deliver the result. Returns the platform used."""
        config = self.s.config
        now = clock.utcnow()
        context = prompt.TurnContext(now=now.astimezone(config.owner.zone), platform="proactive",
                                     owner_name=config.owner.name,
                                     thoughts=tuple(self.s.mind.recent_thoughts(3)))
        messages = [
            {"role": "system", "content": prompt.system_prompt(self.s.persona, context)},
            *prompt.history_messages(self.s.history.recent(12), config.owner.zone),
            {"role": "user", "content": "[SYSTEM, not from the owner] " + instruction
             + "\nWrite the message you send to the owner now, and finish with `respond`."},
        ]
        try:
            result = await self.agent.run(messages, ToolContext("proactive", owner_request="", background=True))
            reply = result.reply
        except LLMError as exc:
            log.warning("proactive turn failed: %s", exc)
            reply = Reply(fallback)
        if not reply.text:
            reply = Reply(fallback, Emotion.NEUTRAL, Action.REMIND)
        if not reply.text:
            return None
        return await self.deliver(reply)

    async def deliver(self, reply: Reply) -> str | None:
        async with self.lock:
            platform = await self.s.notifier.deliver(reply)
            if platform:
                self.s.history.append("assistant", reply.text, platform)
            else:
                log.warning("no surface could deliver a proactive message")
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

    # ---- housekeeping -------------------------------------------------
    def _spawn(self, coroutine) -> None:
        task = asyncio.create_task(coroutine)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def close(self) -> None:
        if self._background:
            await asyncio.wait(self._background, timeout=30)


def _history_text(inbound: Inbound) -> str:
    text = inbound.text.strip()
    if inbound.images:
        text += f" [{len(inbound.images)} image(s)]"
    return text
