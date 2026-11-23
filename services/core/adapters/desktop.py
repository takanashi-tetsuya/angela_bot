"""Pass explicit desktop chat turns to the same runtime as the other platform adapters."""
from __future__ import annotations

import asyncio
from pathlib import Path

from packages.protocol.contracts.identity import PlatformIdentity
from services.core.event_bus import EventBus
from services.core.state_manager import StateManager


async def create_desktop_runtime():
    from services.core.chatbot.settings import configure_local_storage, load_environment

    load_environment()
    configure_local_storage(Path("data/desktop"))
    from services.core.chatbot.runtime import AdapterRuntime

    return await AdapterRuntime.create()


class DesktopChat:
    """Share a lazily initialized runtime and a stable local identity across reconnects."""

    def __init__(self, runtime_factory=create_desktop_runtime) -> None:
        self._factory = runtime_factory
        self._runtime = None
        self._lock = asyncio.Lock()
        self._identity = PlatformIdentity("desktop", "local")

    async def handle(self, text: str, bus: EventBus, state: StateManager) -> None:
        async def send(reply: str) -> None:
            await state.set_avatar("happy", "talk")
            # Even six-byte JSON control escapes fit inside a single 64 KiB frame.
            for offset in range(0, len(reply), 10000):
                await bus.publish("chat.reply", text=reply[offset:offset + 10000])

        await state.set_avatar("thinking")
        try:
            async with self._lock:
                if self._runtime is None:
                    self._runtime = await self._factory()
            delivered = await self._runtime.process_message(
                identity=self._identity, text=text, conversation_key=self._identity.key + ":session:default",
                send_text=send,
            )
            if not delivered:
                await bus.publish("error", message="無法完成這次對話。")
        finally:
            await state.set_avatar("neutral")

    async def close(self) -> None:
        if self._runtime is not None:
            await self._runtime.close()
            self._runtime = None
