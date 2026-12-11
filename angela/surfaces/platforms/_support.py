"""The small API the platform transports were written against.

The transports keep their original shape: they build an identity, apply their
own access options, and submit text to a debounced dispatcher. Everything
behind that (owner check, de-duplication, the turn itself) is Angela's.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from angela.domain import Identity, Image, Inbound, SimpleChannel

if TYPE_CHECKING:
    from angela.conversation.assistant import Assistant

PlatformIdentity = Identity
SendText = Callable[[str], Awaitable[None]]
SetTyping = Callable[[bool], Awaitable[None]]
ImageAttachment = tuple[bytes, str]

log = logging.getLogger("angela.platforms")


def setup_logger(name: str) -> logging.Logger:
    return logging.getLogger(name.replace("services.core.adapters", "angela.platforms"))


def load_environment() -> None:
    """Environment is loaded once at start-up by Angela."""


# ---- access options (unchanged semantics) -----------------------------------
_TRUE_VALUES = {"true", "1", "yes", "on"}
_FALSE_VALUES = {"false", "0", "no", "off", ""}


def _boolean_env(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    normalized = raw.strip().casefold()
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES:
        return False
    raise ValueError(f"{name} must be true or false, got {raw!r}")


def whitelist_enabled(platform: str) -> bool:
    return _boolean_env(f"{platform.upper()}_WHITELIST_ENABLED", False)


def whitelist_values(platform: str, env_name: str) -> set[str]:
    if not whitelist_enabled(platform):
        return set()
    return {part.strip() for part in os.getenv(env_name, "").split(",") if part.strip()}


def require_access_policy(platform: str, *allowlist_envs: str) -> None:
    if not whitelist_enabled(platform):
        return
    if any(os.getenv(name, "").strip() for name in allowlist_envs):
        return
    raise ValueError(f"{platform} whitelist is enabled but empty: configure one of "
                     f"{', '.join(allowlist_envs)} or disable {platform.upper()}_WHITELIST_ENABLED")


# ---- text --------------------------------------------------------------------
def split_message(text: str, limit: int) -> list[str]:
    """Split a message while preferring paragraph and word boundaries."""
    if limit < 1:
        raise ValueError("message limit must be positive")
    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        window = remaining[:limit]
        cut = max(window.rfind("\n\n"), window.rfind("\n"))
        if cut < limit // 3:
            spaces = [m.start() for m in re.finditer(r"[\s。！？!?]", window)]
            cut = spaces[-1] + 1 if spaces and spaces[-1] >= limit // 3 else limit
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining or not chunks:
        chunks.append(remaining)
    return chunks


# ---- runtime and dispatcher ----------------------------------------------------
class AdapterRuntime:
    """What a transport holds on to: the assistant and its settings."""

    def __init__(self, assistant: Assistant) -> None:
        self.assistant = assistant
        self.debounce_seconds = assistant.s.config.conversation.debounce_seconds

    @classmethod
    async def create(cls) -> AdapterRuntime:
        raise RuntimeError("platforms run inside Angela; start them with `angela run`")

    async def close(self) -> None:
        return None


@dataclass(slots=True)
class _Batch:
    identity: Identity
    channel: SimpleChannel
    on_delivered: Callable[[], None] | None
    texts: list[str] = field(default_factory=list)
    images: list[Image] = field(default_factory=list)
    events: list[str] = field(default_factory=list)
    revision: int = 0


class DebouncedDispatcher:
    """Merge a burst of owner messages into one turn; ignore everyone else."""

    def __init__(self, runtime: AdapterRuntime, wait_seconds: float | None = None) -> None:
        self.runtime = runtime
        self.wait_seconds = runtime.debounce_seconds if wait_seconds is None else wait_seconds
        self._queued: set[tuple[str, str]] = set()
        self._pending: dict[tuple[str, str], _Batch] = {}
        self._tasks: dict[tuple[str, str], asyncio.Task[None]] = {}

    def submit(self, *, conversation_key: str, identity: Identity, text: str, send_text: SendText,
               set_typing: SetTyping | None = None, images: Sequence[ImageAttachment] | None = None,
               event_id: str | None = None, event_scope: str | None = None,
               on_delivered: Callable[[], None] | None = None) -> bool:
        assistant = self.runtime.assistant
        if not assistant.is_owner(identity.platform, identity.user_id):
            log.info("ignored a message from %s, who is not the owner", identity.key)
            return False
        clean = text.strip()
        if not clean and not images:
            return False
        event_key = f"{event_scope or conversation_key}:{event_id}" if event_id else None
        if event_key and ((identity.platform, event_key) in self._queued
                          or assistant.s.history.seen(identity.platform, event_key)):
            log.info("ignored a repeated %s event", identity.platform)
            return False
        key = (identity.key, conversation_key)
        batch = self._pending.get(key)
        channel = SimpleChannel(identity.platform, send_text, set_typing)
        if batch is None:
            batch = self._pending[key] = _Batch(identity, channel, on_delivered)
        if clean:
            batch.texts.append(clean)
        batch.images.extend(Image(data, mime) for data, mime in images or ())
        if event_key:
            self._queued.add((identity.platform, event_key))
            batch.events.append(event_key)
        batch.identity, batch.channel, batch.on_delivered = identity, channel, on_delivered
        batch.revision += 1
        if key not in self._tasks:
            self._tasks[key] = asyncio.create_task(self._worker(key))
        return True

    async def _worker(self, key: tuple[str, str]) -> None:
        assistant = self.runtime.assistant
        try:
            while (batch := self._pending.get(key)) is not None:
                version = batch.revision
                await asyncio.sleep(self.wait_seconds)
                if batch.revision != version:
                    continue
                del self._pending[key]
                inbound = Inbound(batch.identity, "\n".join(batch.texts), tuple(batch.images), tuple(batch.events))
                try:
                    await assistant.handle(inbound, batch.channel)
                except Exception:
                    log.exception("turn on %s failed", batch.identity.platform)
                    continue
                finally:
                    for event in batch.events:
                        self._queued.discard((batch.identity.platform, event))
                if batch.on_delivered is not None:
                    batch.on_delivered()
        finally:
            if self._tasks.get(key) is asyncio.current_task():
                self._tasks.pop(key, None)

    async def close(self) -> None:
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._pending.clear()
        self._queued.clear()
