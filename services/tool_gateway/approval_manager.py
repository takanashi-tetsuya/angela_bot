"""One-shot approval handles with monotonic expiry and connection-local ownership."""
from collections.abc import Callable
from dataclasses import dataclass
from threading import Lock
from time import monotonic
from uuid import uuid4

from .policy_engine import Command


@dataclass(frozen=True, slots=True)
class ApprovalRequest:
    request_id: str
    command: Command
    expires_at: float
    task_id: str = ""
    execution_id: str = ""


class ApprovalManager:
    def __init__(self, clock: Callable[[], float] = monotonic):
        self._clock = clock
        self._lock = Lock()
        self._closed = False
        self._pending: dict[str, ApprovalRequest] = {}

    def issue(self, command: Command, ttl: int, *, request_id: str | None = None) -> ApprovalRequest:
        with self._lock:
            if self._closed:
                raise ValueError("Tool session is closed")
            now = self._clock()
            self._pending = {key: req for key, req in self._pending.items() if req.expires_at > now}
            if len(self._pending) >= 32:
                raise ValueError("Too many pending approvals")
            request = ApprovalRequest(request_id or uuid4().hex, command, now + ttl)
            self._pending[request.request_id] = request
            return request

    def consume(self, request_id: str) -> ApprovalRequest:
        with self._lock:
            request = self._pending.pop(request_id, None) if type(request_id) is str else None
            if request is None or request.expires_at <= self._clock():
                raise ValueError("Unknown or expired approval request")
            return request

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._pending.clear()
