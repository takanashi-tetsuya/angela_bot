"""Delivers messages Angela starts herself (reminders, research, outreach)."""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from angela.domain import Channel, Reply

log = logging.getLogger(__name__)

Push = Callable[[Reply], Awaitable[None]]


class Notifier:
    """Desktop first when it is open, then the configured platform, then wherever the owner spoke last."""

    def __init__(self, preferred: str) -> None:
        self.preferred = preferred
        self.pushes: dict[str, Push] = {}
        self.recent: dict[str, Channel] = {}
        self._order: list[str] = []

    def register_push(self, platform: str, push: Push) -> None:
        self.pushes[platform] = push

    def unregister_push(self, platform: str) -> None:
        self.pushes.pop(platform, None)

    def observe(self, channel: Channel) -> None:
        """Remember the latest channel per platform so a reply can reach the owner there later."""
        self.recent[channel.platform] = channel
        if channel.platform in self._order:
            self._order.remove(channel.platform)
        self._order.append(channel.platform)

    def candidates(self, prefer: str | None = None) -> list[tuple[str, Push]]:
        routes: list[tuple[str, Push]] = []
        if prefer in self.pushes:
            routes.append((prefer, self.pushes[prefer]))
        if prefer in self.recent:
            routes.append((prefer, _channel_push(self.recent[prefer])))
        if "desktop" in self.pushes:
            routes.append(("desktop", self.pushes["desktop"]))
        if self.preferred in self.pushes:
            routes.append((self.preferred, self.pushes[self.preferred]))
        for platform in [self.preferred, *reversed(self._order)]:
            channel = self.recent.get(platform)
            if channel is not None:
                routes.append((platform, _channel_push(channel)))
        routes += [(platform, push) for platform, push in self.pushes.items()]
        seen: set[str] = set()
        return [(p, push) for p, push in routes if not (p in seen or seen.add(p))]

    async def deliver(self, reply: Reply, *, prefer: str | None = None) -> str | None:
        """Try every app that can reach the owner, the preferred one first. Returns the one that took it."""
        for platform, push in self.candidates(prefer):
            try:
                await push(reply)
            except Exception as exc:  # noqa: BLE001 - try the next route
                log.warning("proactive delivery via %s failed: %s", platform, exc)
                continue
            return platform
        return None


def _channel_push(channel: Channel) -> Push:
    async def push(reply: Reply) -> None:
        await channel.present(reply)
        await channel.send(reply.text)
    return push
