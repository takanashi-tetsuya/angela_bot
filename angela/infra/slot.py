"""One model request at a time on the local GPU, with the owner first.

An owner turn holds the slot for its whole duration. Background work (Mind tasks,
reflection, memory writes, screen glances) waits until no owner turn is active,
and a background job that is running when the owner speaks is cancelled; its
steps are already in the event store, so it resumes later where it stopped.
"""
from __future__ import annotations

import asyncio
import contextvars
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

# True inside background work; model requests made there wait for the owner.
BACKGROUND: contextvars.ContextVar[bool] = contextvars.ContextVar("angela_background", default=False)


class Preempted(Exception):
    """A background job gave way to an owner turn."""


class InferenceSlot:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._owners = 0
        self._idle = asyncio.Event()
        self._idle.set()
        self._jobs: set[asyncio.Task] = set()
        self._preempted: set[asyncio.Task] = set()

    @property
    def owner_active(self) -> bool:
        return self._owners > 0

    @asynccontextmanager
    async def owner_turn(self) -> AsyncIterator[None]:
        self._owners += 1
        self._idle.clear()
        for job in list(self._jobs):
            if not job.done():
                self._preempted.add(job)
                job.cancel()
        try:
            yield
        finally:
            self._owners -= 1
            if not self._owners:
                self._idle.set()

    async def wait_for_owner(self) -> None:
        await self._idle.wait()

    @asynccontextmanager
    async def background_job(self) -> AsyncIterator[None]:
        """Run preemptible background work. Raises Preempted when the owner interrupts it."""
        task = asyncio.current_task()
        assert task is not None
        await self._idle.wait()
        token = BACKGROUND.set(True)
        self._jobs.add(task)
        try:
            yield
        except asyncio.CancelledError:
            if task in self._preempted:
                self._preempted.discard(task)
                task.uncancel()
                raise Preempted from None
            raise
        finally:
            self._jobs.discard(task)
            self._preempted.discard(task)
            BACKGROUND.reset(token)

    @asynccontextmanager
    async def request(self) -> AsyncIterator[None]:
        """Hold the slot for one model request; background requests let owner turns go first."""
        if BACKGROUND.get():
            while True:
                await self._idle.wait()
                await self._lock.acquire()
                if not self._owners:
                    break
                self._lock.release()
        else:
            await self._lock.acquire()
        try:
            yield
        finally:
            self._lock.release()

    @asynccontextmanager
    async def background(self) -> AsyncIterator[None]:
        """Mark non-preemptible background work (memory writes): it waits for the owner but is not cancelled."""
        await self._idle.wait()
        token = BACKGROUND.set(True)
        try:
            yield
        finally:
            BACKGROUND.reset(token)
