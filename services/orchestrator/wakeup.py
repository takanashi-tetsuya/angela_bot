"""Coalesce time, IPC and child-completion signals without keeping a model running."""
import asyncio


class Wakeup:
    def __init__(self):
        self.signal = asyncio.Event()

    def notify(self):
        self.signal.set()

    async def wait(self, timeout):
        try:
            await asyncio.wait_for(self.signal.wait(), timeout=max(0.05, timeout))
        except TimeoutError:
            pass
        self.signal.clear()
