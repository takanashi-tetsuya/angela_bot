"""Core data types shared by every layer. This module imports nothing from Angela."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Protocol


class Emotion(StrEnum):
    NEUTRAL = "neutral"
    HAPPY = "happy"
    SAD = "sad"
    ANGRY = "angry"
    SURPRISED = "surprised"
    CONFUSED = "confused"
    CURIOUS = "curious"
    RELAXED = "relaxed"
    SOFT = "soft"
    EXCITED = "excited"


class Action(StrEnum):
    IDLE = "idle"
    THINK = "think"
    SPEAK = "speak"
    WORK = "work"
    REMIND = "remind"
    CONFUSED = "confused"
    WALK = "walk"


@dataclass(frozen=True, slots=True)
class Identity:
    platform: str
    user_id: str
    display_name: str = ""

    @property
    def key(self) -> str:
        return f"{self.platform}:{self.user_id}"


@dataclass(frozen=True, slots=True)
class Image:
    data: bytes
    mime: str


@dataclass(frozen=True, slots=True)
class Inbound:
    """One message (or a debounced batch) from the owner on some surface."""

    identity: Identity
    text: str
    images: tuple[Image, ...] = ()
    event_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Reply:
    text: str
    emotion: Emotion = Emotion.NEUTRAL
    action: Action = Action.SPEAK


class Channel(Protocol):
    """Where a reply goes. ``send`` returns only after the platform accepted it."""

    platform: str

    async def send(self, text: str) -> None: ...

    async def typing(self, active: bool) -> None: ...

    async def present(self, reply: Reply) -> None: ...


@dataclass(slots=True)
class SimpleChannel:
    """A channel built from callables; the common case for chat platforms."""

    platform: str
    send_text: Callable[[str], Awaitable[None]]
    set_typing: Callable[[bool], Awaitable[None]] | None = None

    async def send(self, text: str) -> None:
        await self.send_text(text)

    async def typing(self, active: bool) -> None:
        if self.set_typing is not None:
            await self.set_typing(active)

    async def present(self, reply: Reply) -> None:
        return None


@dataclass(frozen=True, slots=True)
class StoredMessage:
    role: str  # "user" | "assistant"
    text: str
    platform: str
    at: datetime


@dataclass(slots=True)
class ToolResult:
    content: str
    # Set when the tool needs the owner's decision before it can finish.
    pending_approval: str | None = None
    extra: dict[str, object] = field(default_factory=dict)
