"""Approved replies and their delivery-bound, idempotent finalization."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass, field
import hashlib
import json
from typing import Any, Awaitable, Callable
from uuid import uuid4

from packages.protocol.contracts.memory import MemoryRoute, RetrievedMemory


def require_live_task():
    task = asyncio.current_task()
    if task is not None and task.cancelling():
        raise asyncio.CancelledError()


@dataclass(slots=True)
class ChatReply:
    text: str
    route: MemoryRoute
    memory: RetrievedMemory
    memory_guard: dict[str, Any] = field(default_factory=dict)
    memory_consolidation: dict[str, Any] = field(default_factory=dict)
    generation_metadata: dict[str, Any] = field(default_factory=dict)
    _bound_text_sha256: str = field(init=False, repr=False)
    timings: dict[str, float | None] = field(default_factory=dict)
    role_state_proposal: dict[str, Any] | None = field(default=None, repr=False)
    delivery_id: str = field(default_factory=lambda: uuid4().hex, kw_only=True)
    memory_recorded_at: str | None = field(default=None, kw_only=True)
    user_recorded_at: str | None = field(default=None, kw_only=True)
    dialog_clarification_of: tuple[str, str] | None = field(default=None, kw_only=True)
    _bound_role_state_sha256: str = field(init=False, repr=False)
    _finalizer: Callable[[], Awaitable[None]] | None = field(
        default=None, repr=False
    )
    pending_memory_receipt: Any | None = field(default=None, repr=False)
    _finalized: bool = field(default=False, repr=False)
    _finalize_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    def __post_init__(self) -> None:
        self._bound_text_sha256 = hashlib.sha256(self.text.encode("utf-8")).hexdigest()
        self.role_state_proposal = deepcopy(self.role_state_proposal)
        self._bound_role_state_sha256 = self._role_state_digest()

    def _role_state_digest(self) -> str:
        encoded = json.dumps([self.delivery_id, self.role_state_proposal], sort_keys=True, ensure_ascii=False,
                             separators=(",", ":"), allow_nan=False).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def assert_text_identity(self) -> None:
        if hashlib.sha256(self.text.encode("utf-8")).hexdigest() != self._bound_text_sha256:
            raise ValueError("chat reply text changed after final approval")
        if self._role_state_digest() != self._bound_role_state_sha256:
            raise ValueError("role state proposal changed or was rebound to a different delivery")

    async def finalize(self) -> None:
        """Commit local conversation side effects at most once."""

        self.assert_text_identity()
        async with self._finalize_lock:
            require_live_task()
            if self._finalized:
                return
            if self._finalizer is not None:
                await self._finalizer()
                self._finalizer = None
            self._finalized = True
