"""One scheduler owns claims. Independent tasks execute concurrently up to the configured cap."""
import asyncio
from collections import deque
import logging

from .wakeup import Wakeup

log = logging.getLogger(__name__)


class Scheduler:
    def __init__(self, store, dispatcher, *, concurrency=3, tick=2.0):
        if not 1 <= concurrency <= 8:
            raise ValueError("Choose between one and eight concurrent tasks")
        self.store = store
        self.dispatcher = dispatcher
        self.concurrency = concurrency
        self.tick = tick
        self.wakeup = Wakeup()
        self.running = {}
        self.decisions = deque()
        self.maintenance = None
        self.stopping = False

    def _done(self, task):
        self.running.pop(task, None)
        if not task.cancelled() and task.exception() is not None:
            log.error("Worker failed to checkpoint (%s)", type(task.exception()).__name__)
        self.wakeup.notify()

    async def run(self):
        while not self.stopping:
            if self.maintenance:
                await self.maintenance()
            while not self.stopping and len(self.running) < self.concurrency:
                claim = self.decisions.popleft() if self.decisions else self.store.claim()
                if claim is None:
                    break
                task = asyncio.create_task(self.dispatcher.execute(claim))
                self.running[task] = claim
                task.add_done_callback(self._done)
            await self.wakeup.wait(self.tick)

    def enqueue(self, claim):
        self.decisions.append(claim)
        self.wakeup.notify()

    async def stop_task(self, task_id):
        self.decisions = deque(c for c in self.decisions if c.task_id != task_id)
        jobs = [job for job, claim in self.running.items() if claim.task_id == task_id]
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)

    async def close(self):
        self.stopping = True
        self.wakeup.notify()
        jobs = tuple(self.running)
        for task in jobs:
            task.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
