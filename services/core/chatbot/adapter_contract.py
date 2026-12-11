"""In-process contracts between chat transports and the shared runtime."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

from packages.protocol.contracts.identity import PlatformIdentity
from services.core.chatbot.event_dedup import EventClaim

SendText = Callable[[str], Awaitable[None]]
SetTyping = Callable[[bool], Awaitable[None]]
ImageAttachment = tuple[bytes, str]


class OnPresentation(Protocol):
    async def __call__(self, *, emotion: str | None = None, action: str | None = None) -> None: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class AdapterMessage:
    """An admitted transport message (or batch), before command and model routing."""

    identity: PlatformIdentity
    text: str
    conversation_key: str | None = None
    images: tuple[ImageAttachment, ...] = ()
    event_claims: tuple[EventClaim, ...] = ()
    public_group_context: str = ""
    voice_turn: bool = False

    @property
    def session_key(self) -> str:
        return self.conversation_key or self.identity.key


@dataclass(frozen=True, slots=True, kw_only=True)
class AdapterDelivery:
    """Transport-owned effects; send_text returns only after transport acceptance."""

    send_text: SendText
    set_typing: SetTyping | None = None
    on_presentation: OnPresentation | None = None


class MessageHandler(Protocol):
    async def handle_message(self, message: AdapterMessage, delivery: AdapterDelivery) -> bool:
        """Return whether the turn was handled, not whether it generated an answer."""
        ...
