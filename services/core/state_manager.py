"""Per-desktop avatar state projected onto the shared event protocol."""
from dataclasses import dataclass

from .event_bus import EventBus


@dataclass(frozen=True)
class AvatarState:
    expression: str = "neutral"
    animation: str = "idle"
    mouth_open: float = 0.0


class StateManager:
    def __init__(self, bus: EventBus) -> None:
        self.bus = bus
        self.avatar = AvatarState()

    async def set_avatar(self, expression: str, animation: str = "idle", mouth_open: float = 0.0) -> None:
        state = AvatarState(expression, animation, mouth_open)
        if state != self.avatar:
            await self.bus.publish("avatar.state", expression=expression, animation=animation, mouth_open=mouth_open)
            self.avatar = state
