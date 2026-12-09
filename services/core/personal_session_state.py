"""One in-memory status projection for the verified personal conversation.

This metadata is not a second history store. The delivery ledger and the
working-context store remain authoritative for actual messages and recovery.
"""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from time import monotonic
from uuid import uuid4
import asyncio


# A task-local observer joins model stages to the enclosing admitted transport
# turn. It is metadata only and does not carry an identity, message or grant.
_generation_observer = ContextVar("personal_generation_observer", default=None)


def observe_generation_phase(phase: str) -> None:
    observer = _generation_observer.get()
    if observer is not None:
        observer(phase)


@dataclass(frozen=True, slots=True)
class SessionEvent:
    turn_id: str
    phase: str
    at: float


class PersonalSessionState:
    def __init__(self, *, max_events=128, clock=monotonic):
        self.clock = clock
        self._events = deque(maxlen=max_events)
        self._active = set()

    def snapshot(self):
        """Immutable copy, with no message content, commands or credentials."""
        return tuple(self._events), len(self._active)

    def _record(self, turn, phase):
        self._events.append(SessionEvent(turn, phase, self.clock()))

    @contextmanager
    def admission(self, *, allowed, send):
        if not allowed:
            token = _generation_observer.set(None)
            try:
                yield send, lambda _handled: None
            finally:
                _generation_observer.reset(token)
            return
        turn = uuid4().hex
        self._active.add(turn)
        self._record(turn, "admitted")
        settled = False

        def observe(phase):
            # Child tasks may inherit the context, but can never append to a
            # settled turn after the enclosing admission has finished.
            if turn in self._active and not settled:
                self._record(turn, phase)

        token = _generation_observer.set(observe)

        async def observed_send(text):
            # The original sender remains the only transport authority.
            await send(text)
            observe("transport_ack")

        def settle(handled):
            nonlocal settled
            if not settled:
                self._record(turn, "handled" if handled else "unconfirmed")
                settled = True

        try:
            yield observed_send, settle
        except asyncio.CancelledError:
            self._record(turn, "cancelled")
            settled = True
            raise
        except BaseException:
            self._record(turn, "failed")
            settled = True
            raise
        finally:
            if not settled:
                self._record(turn, "unconfirmed")
            self._active.discard(turn)
            _generation_observer.reset(token)
