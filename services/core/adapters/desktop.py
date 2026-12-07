"""Pass explicit desktop chat turns to the same runtime as the other platform adapters."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from functools import partial
import logging
import os
from pathlib import Path

from packages.protocol.contracts.identity import PlatformIdentity
from services.core.chatbot.character_life import CharacterLife
from services.core.chatbot.delivery import DeliveryLedger
from services.core.chatbot.call_options import accepts_keyword
from services.core.event_bus import EventBus
from services.core.state_manager import StateManager
from services.core.chatbot.persona import angela_profile as desktop_profile, use_persona


logger = logging.getLogger(__name__)


async def create_desktop_runtime(*, character_life=None, local_model=None):
    from services.core.plugin_manager import load_memory
    from services.core.chatbot.llm.engine import EngineFactory
    from services.core.chatbot.settings import configure_local_storage, load_environment

    load_environment()
    # A linked owner uses the existing Telegram ledger and memory directory.
    # Do not mutate the platform storage settings in the shared Core.
    if not getattr(character_life, "personal_owner", None):
        configure_local_storage(Path("data/desktop"))
    from services.core.chatbot.runtime import AdapterRuntime

    profile = desktop_profile()
    with use_persona(profile):
        return await AdapterRuntime.create(memory_factory=load_memory,
                                           character_life=character_life,
                                           engine_factory=partial(EngineFactory.local, model=local_model)
                                           if local_model is not None else None)


class DesktopChat:
    """Share a lazily initialized runtime and a stable local identity across reconnects."""

    def __init__(self, runtime_factory=create_desktop_runtime, *, local_model=None) -> None:
        self._factory = runtime_factory
        self._runtime = None
        self._lock = asyncio.Lock()
        self._identity = PlatformIdentity("desktop", "local")
        self._last_spoken_receipt = None
        self._feature_topic = None
        self._life = None
        self._local_model = local_model

    def bind_mind(self, mind) -> None:
        """Connect before opening/recovering the delivery ledger."""
        if self._runtime is not None:
            raise RuntimeError("Bind the character before creating the chat runtime")
        from packages.protocol.contracts.personal_owner import PersonalOwner
        owner = PersonalOwner.configured()
        if owner and self._factory is create_desktop_runtime:
            from services.core.chatbot.telegram_life import SharedPersonalLife
            self._life = SharedPersonalLife(mind, owner)
        else:
            self._life = CharacterLife(mind)

    async def _open_runtime(self):
        if self._runtime is None:
            options = {}
            if self._life and accepts_keyword(self._factory, "character_life"):
                options["character_life"] = self._life
            if self._local_model and accepts_keyword(self._factory, "local_model"):
                options["local_model"] = self._local_model
            self._runtime = await self._factory(**options)
        return self._runtime

    async def messaging_runtime(self):
        """Return the one owned adapter runtime; transports never create a second Core."""
        async with self._lock:
            return await self._open_runtime()

    async def recover_character_handoffs(self) -> None:
        from services.core.chatbot import settings

        if (self._life is None or self._life.mode not in {"active", "shadow"}
                or self._factory is not create_desktop_runtime or self._life.runtime.store is None):
            return
        if getattr(self._life, "personal_owner", None):
            # Personal memory preserves existing platform ledger; recover through
            # its actual configuration once, before either transport starts.
            await self.messaging_runtime()
            return
        path = settings.PROJECT_ROOT / "data/desktop/delivery.sqlite"
        try:
            if DeliveryLedger.needs_character_recovery(path, self._life.mode):
                async with self._lock:
                    await self._open_runtime()  # Production startup replays only local commits.
        except Exception as exc:
            # An unavailable memory store cannot stop the independent character. The
            # ledger retains the handoff, so the next chat or startup can retry locally.
            logger.warning("Desktop character delivery recovery deferred (%s)", type(exc).__name__)

    async def task_presentation_context(self) -> dict:
        from services.orchestrator.context_builder import presentation_context

        return await presentation_context(self._runtime, self._identity, self._identity.key + ":session:default")

    def relationship_revision(self) -> int:
        """Read only the existing psychology plugin's revision for the current persona."""
        from services.core.plugin_manager import existing_relationship_revision
        from packages.protocol.contracts.paths import application_home
        from services.core.chatbot.persona import get_dynamic_persona_prompt

        plugin = getattr(self._runtime, "psychology_plugin", None)
        if plugin:
            path = plugin.store.path
        elif self._runtime is None and self._factory is create_desktop_runtime:
            path = application_home() / os.getenv("AEVNEMA_ROLE_STATE_PATH", "data/desktop/role_state.sqlite")
        else:
            return 0
        with use_persona(desktop_profile()):
            return existing_relationship_revision(path, self._identity, get_dynamic_persona_prompt(),
                                                  plugin_loaded=bool(plugin))

    async def handle(self, text: str, bus: EventBus, state: StateManager, *, previous_speech=None,
                     voice_turn: bool = False, local_reply: Callable[[], Awaitable[str]] | None = None) -> None:
        async def send(reply: str) -> None:
            if state.speaking:
                # The runtime delivers each paragraph independently.
                reply = "\n\n" + reply
            await state.begin_speech()
            # Even six-byte JSON control escapes fit inside a single 64 KiB frame.
            for offset in range(0, len(reply), 10000):
                await bus.publish("chat.reply", text=reply[offset:offset + 10000])

        await state.thinking()
        try:
            previous_topic, self._feature_topic = self._feature_topic, None
            if local_reply is not None:
                # The ordinary desktop text/voice lifecycle presents the answer. Screen
                # observations stay out of cloud chat history, retrieval and durable transcripts.
                await send(await local_reply())
                return
            if self._life:
                feature = await self._life.local_feature_reply(text, previous_topic)
                if feature:
                    reply, self._feature_topic = feature
                    await send(reply)
                    return
                reflection = self._life.local_focus_reply(text)
                if reflection is not None:
                    await send(reflection)
                    return
            async with self._lock:
                await self._open_runtime()
                if previous_speech and previous_speech["id"] != self._last_spoken_receipt:
                    coordinator = getattr(self._runtime, "coordinator", None)
                    if coordinator:
                        coordinator.sessions.add(self._identity.key + ":session:default", "assistant",
                            previous_speech["text"], message_id="autonomy:" + previous_speech["id"])
                    self._last_spoken_receipt = previous_speech["id"]
            options = {}
            if voice_turn and accepts_keyword(self._runtime.process_message, "voice_turn"):
                options["voice_turn"] = True
            if accepts_keyword(self._runtime.process_message, "on_presentation"):
                options["on_presentation"] = state.reaction
            with use_persona(desktop_profile()):
                delivered = await self._runtime.process_message(
                    identity=self._identity, text=text, conversation_key=self._identity.key + ":session:default",
                    send_text=send, **options,
                )
            if not delivered:
                await bus.publish("error", message="今回は会話を続けられなかったわ。もう一度聞いてくれる？")
        finally:
            await state.finish_turn()

    async def close(self) -> None:
        if self._runtime is not None:
            await self._runtime.close()
            self._runtime = None
