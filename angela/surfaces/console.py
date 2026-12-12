"""Talk to Angela in a terminal."""
from __future__ import annotations

import asyncio
import sys

from angela.conversation.assistant import Assistant
from angela.domain import Identity, Inbound, Reply

IDENTITY = Identity("console", "owner", "owner")


class ConsoleChannel:
    platform = "console"

    async def send(self, text: str) -> None:
        print(f"\nAngela> {text}\n", flush=True)

    async def typing(self, active: bool) -> None:
        if active:
            print("…", end="", flush=True)

    async def present(self, reply: Reply) -> None:
        return None


async def run_console(assistant: Assistant) -> None:
    channel = ConsoleChannel()
    assistant.s.notifier.register_push("console", lambda reply: channel.send(reply.text))
    loop = asyncio.get_running_loop()
    print("Angela console. /help for commands, Ctrl-D to quit.", flush=True)
    while True:
        line = await loop.run_in_executor(None, sys.stdin.readline)
        if not line:
            break
        if line.strip():
            await assistant.handle(Inbound(IDENTITY, line.strip()), channel)
