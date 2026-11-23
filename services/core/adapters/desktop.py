"""Pass explicit desktop chat turns to the same runtime as the other platform adapters."""
from __future__ import annotations

import asyncio
from functools import partial
from pathlib import Path

from packages.protocol.contracts.identity import PlatformIdentity
from services.core.chatbot.call_options import accepts_keyword
from services.core.event_bus import EventBus
from services.core.state_manager import StateManager
from services.core.chatbot.persona import use_persona
from services.core.chatbot.settings import resource_path


def desktop_profile() -> Path:
    return resource_path("prompts/angela_2014.toml")


async def create_desktop_runtime():
    from services.core.plugin_manager import load_memory
    from services.core.chatbot.settings import configure_local_storage, load_environment

    load_environment()
    configure_local_storage(Path("data/desktop"))
    from services.core.chatbot.runtime import AdapterRuntime

    profile = desktop_profile()
    with use_persona(profile):
        return await AdapterRuntime.create(memory_factory=partial(load_memory, character_profile=profile))


class DesktopChat:
    """Share a lazily initialized runtime and a stable local identity across reconnects."""

    def __init__(self, runtime_factory=create_desktop_runtime) -> None:
        self._factory = runtime_factory
        self._runtime = None
        self._lock = asyncio.Lock()
        self._identity = PlatformIdentity("desktop", "local")

    async def task_presentation_context(self) -> dict:
        from services.orchestrator.context_builder import presentation_context

        return await presentation_context(self._runtime, self._identity, self._identity.key + ":session:default")

    async def handle(self, text: str, bus: EventBus, state: StateManager) -> None:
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
            async with self._lock:
                if self._runtime is None:
                    self._runtime = await self._factory()
            options = {}
            if accepts_keyword(self._runtime.process_message, "on_presentation"):
                options["on_presentation"] = state.reaction
            with use_persona(desktop_profile()):
                delivered = await self._runtime.process_message(
                    identity=self._identity, text=text, conversation_key=self._identity.key + ":session:default",
                    send_text=send, **options,
                )
            if not delivered:
                await bus.publish("error", message="無法完成這次對話。")
        finally:
            await state.finish_turn()

    async def close(self) -> None:
        if self._runtime is not None:
            await self._runtime.close()
            self._runtime = None
