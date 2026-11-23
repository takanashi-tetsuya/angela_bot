"""Translate one desktop session's chatbot lifecycle and model cues into avatar events."""
import asyncio
from contextlib import asynccontextmanager

from .event_bus import EventBus


class StateManager:
    def __init__(self, bus: EventBus) -> None:
        self.bus = bus
        self.activity = "idle"
        self.emotion: str | None = None
        self.action = "idle"
        self.speaking = False
        # Tool approvals and chat delivery can be active on the same connection.
        self._transition = asyncio.Lock()

    async def _activity(self, value: str) -> None:
        if self.activity != value:
            await self.bus.publish("avatar.state", state=value)
            self.activity = value

    async def _action(self, value: str) -> None:
        if self.action != value:
            await self.bus.publish("avatar.action", action=value)
            self.action = value

    async def _emotion(self, value: str) -> None:
        if self.emotion != value:
            await self.bus.publish("avatar.emotion", emotion=value)
            self.emotion = value

    async def thinking(self) -> None:
        async with self._transition:
            await self._activity("thinking")
            await self._action("think")
            await self._emotion("neutral")

    async def reaction(self, *, emotion: str | None = None, action: str | None = None) -> None:
        """Only bounded presentation fields from a validated plan cross this interface."""
        async with self._transition:
            if emotion:
                await self._emotion(emotion)
            if action:
                await self._action(action)

    async def begin_speech(self) -> None:
        async with self._transition:
            if not self.speaking:
                await self._activity("speaking")
                if self.action in ("idle", "think"):
                    await self._action("speak")
                await self.bus.publish("speech.start")
                self.speaking = True

    async def finish_turn(self) -> None:
        async with self._transition:
            if self.speaking:
                self.speaking = False
                await self.bus.publish("speech.end")
            await self._activity("idle")
            await self._action("idle")

    @asynccontextmanager
    async def running_tool(self, approved: bool):
        async with self._transition:
            if approved and self.activity == "idle":
                await self._activity("working")
                await self._action("work")
        try:
            yield
        finally:
            async with self._transition:
                if self.activity == "working":
                    await self._activity("idle")
                    await self._action("idle")
