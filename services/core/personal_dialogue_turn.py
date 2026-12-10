"""State of one bounded personal dialogue, independent of any model protocol.

The closed capabilities here are personal-memory recall, published-name lookup,
and (only when explicitly admitted by Gateway) Gateway-reviewed sandbox command
proposals. Models can never register arbitrary tools or invoke the sandbox
helper directly; every sandbox proposal passes through the Gateway bridge and
returns a typed observation. Arguments and returned evidence live only in the turn.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import json
import re

_READ_STATUSES = frozenset({"ok", "empty", "unavailable", "denied"})
_SANDBOX_STATUSES = frozenset(
    {"ok", "failed", "timed_out", "denied", "approval_required", "interrupted", "unavailable"}
)
DEFAULT_MAX_SANDBOX_STEPS = 3
MAX_SANDBOX_STEPS_LIMIT = 6


class DialogueRead(str, Enum):
    MEMORY = "recall_personal_memory"
    MEMORY_NOTE = "memory_note_upsert"
    PUBLIC_NAME = "search_public_name"
    SANDBOX_EXEC = "run_sandbox_command"


@dataclass(frozen=True, slots=True)
class ReadIntent:
    call_id: str
    capability: DialogueRead
    arguments: str | None

    @property
    def values(self):
        try:
            return json.loads(self.arguments) if self.arguments is not None else None
        except (ValueError, RecursionError):
            return None


@dataclass(frozen=True, slots=True)
class ReadDecision:
    intent: ReadIntent
    assistant_content: str


@dataclass(frozen=True, slots=True)
class DialogueAnswer:
    text: str


@dataclass(frozen=True, slots=True)
class ReadOutcome:
    intent: ReadIntent
    result: dict


@dataclass(frozen=True, slots=True)
class SandboxObservation:
    """Typed observation returned to the model loop from a Gateway-reviewed sandbox action."""

    status: str
    execution_id: str
    request_id: str = ""
    exit_code: int | None = None
    output: str = ""
    output_truncated_for_context: bool = False
    original_output_bytes: int = 0
    timed_out: bool = False
    output_truncated_by_sandbox: bool = False
    writable_roots: tuple[str, ...] = ()
    new_writable_roots: tuple[str, ...] = ()
    allowed_domains: tuple[str, ...] = ()
    network_mode: str = "restricted"
    denial_reason: str = ""
    retryable: bool = True
    receipt_resolved: bool = False

    def __post_init__(self) -> None:
        if self.status not in _SANDBOX_STATUSES:
            raise ValueError(f"Invalid sandbox observation status: {self.status!r}")

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "status": self.status,
            "execution_id": self.execution_id,
            "exit_code": self.exit_code,
            "output": self.output,
            "output_truncated_for_context": self.output_truncated_for_context,
            "original_output_bytes": self.original_output_bytes,
            "timed_out": self.timed_out,
            "output_truncated_by_sandbox": self.output_truncated_by_sandbox,
            "writable_roots": list(self.writable_roots),
            "allowed_domains": list(self.allowed_domains),
            "network_mode": self.network_mode,
            "retryable": self.retryable,
            "receipt_resolved": self.receipt_resolved,
        }
        if self.request_id:
            payload["request_id"] = self.request_id
        if self.new_writable_roots:
            payload["new_writable_roots"] = list(self.new_writable_roots)
        if self.denial_reason:
            payload["denial_reason"] = self.denial_reason
        return payload


@dataclass(slots=True)
class PersonalDialogueTurn:
    """Validate model decisions, pair observations, and enforce turn bounds."""

    available: tuple[DialogueRead, ...]
    max_sandbox_steps: int = DEFAULT_MAX_SANDBOX_STEPS
    _offered: tuple[DialogueRead, ...] = field(init=False)
    _seen: set[str] = field(default_factory=set, init=False)
    _pending: ReadIntent | None = field(default=None, init=False)
    _memory_steps: int = field(default=0, init=False)
    _sandbox_steps: int = field(default=0, init=False)
    outcomes: list[ReadOutcome] = field(default_factory=list, init=False)
    finished: bool = field(default=False, init=False)

    def __post_init__(self):
        if (not self.available or any(not isinstance(cap, DialogueRead) for cap in self.available)
                or len(set(self.available)) != len(self.available)):
            raise ValueError("Invalid personal dialogue capability set")
        if type(self.max_sandbox_steps) is not int or not (1 <= self.max_sandbox_steps <= MAX_SANDBOX_STEPS_LIMIT):
            raise ValueError(f"max_sandbox_steps must be an integer in 1..{MAX_SANDBOX_STEPS_LIMIT}")
        self._offered = self.available

    @property
    def offered(self):
        return self._offered

    def accept(self, intent: ReadIntent) -> None:
        if self.finished or self._pending is not None:
            raise ValueError("Dialogue cannot accept another action")
        if (not isinstance(intent.capability, DialogueRead) or intent.capability not in self.available
                or intent.call_id in self._seen
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", intent.call_id)):
            raise ValueError("Unregistered or invalid personal dialogue action")
        self._seen.add(intent.call_id)
        self._pending = intent

    def observe(self, outcome: ReadOutcome) -> None:
        if self._pending is None or outcome.intent != self._pending:
            raise ValueError("Observation must match the pending action")
        status = outcome.result.get("status")
        if outcome.intent.capability is DialogueRead.SANDBOX_EXEC:
            if status not in _SANDBOX_STATUSES:
                raise ValueError("Invalid sandbox execution observation")
        elif status not in _READ_STATUSES:
            raise ValueError("Invalid personal read observation")

        self.outcomes.append(outcome)
        self._pending = None

        if outcome.intent.capability is DialogueRead.MEMORY:
            self._memory_steps += 1
            # Private recall can never produce a subsequent external public lookup.
            self._offered = tuple(cap for cap in self._offered if cap is not DialogueRead.PUBLIC_NAME)
            next_available: list[DialogueRead] = []
            for cap in self.available:
                if cap is DialogueRead.PUBLIC_NAME:
                    continue
                if cap is DialogueRead.MEMORY and self._memory_steps >= 2:
                    continue
                next_available.append(cap)
            self.available = tuple(next_available)
        elif outcome.intent.capability is DialogueRead.MEMORY_NOTE:
            # One bounded note update per turn. Notes are supplied automatically.
            self.available = tuple(cap for cap in self.available if cap not in
                                   {DialogueRead.MEMORY_NOTE, DialogueRead.PUBLIC_NAME})
            self._offered = tuple(cap for cap in self._offered if cap not in
                                  {DialogueRead.MEMORY_NOTE, DialogueRead.PUBLIC_NAME})
        elif outcome.intent.capability is DialogueRead.PUBLIC_NAME:
            # Public lookup remains a single bounded read unless sandbox execution is also admitted.
            self.available = tuple(cap for cap in self.available if cap is DialogueRead.SANDBOX_EXEC)
        elif outcome.intent.capability is DialogueRead.SANDBOX_EXEC:
            self._sandbox_steps += 1
            # Stop proposing further sandbox commands once human approval is pending,
            # an interrupted receipt needs inspection, or the per-turn sandbox budget is spent.
            if status in {"approval_required", "interrupted"} or self._sandbox_steps >= self.max_sandbox_steps:
                self.available = tuple(cap for cap in self.available if cap is not DialogueRead.SANDBOX_EXEC)

    def complete(self) -> None:
        if self.finished or self._pending is not None:
            raise ValueError("Cannot finish with an unresolved action")
        self.finished = True

    async def run(
        self,
        provider,
        *,
        read_memory,
        read_public_name,
        write_memory_note=None,
        run_sandbox=None,
        on_observation=None,
    ):
        """Own the actual decide → action → observe → decide lifecycle.

        Only the closed capabilities admitted in ``self.available`` can be
        dispatched. Sandbox commands MUST pass through a Gateway-backed
        ``run_sandbox`` callback; the turn loop has no direct helper authority.
        """
        if DialogueRead.SANDBOX_EXEC in self.available and run_sandbox is None:
            raise ValueError("Sandbox capability requires a Gateway-backed run_sandbox handler")

        if DialogueRead.MEMORY_NOTE in self.available and write_memory_note is None:
            raise ValueError("Memory note capability requires an owner-bound handler")

        while not self.finished:
            decision = await provider.decide(self.offered, allow_read=bool(self.available))
            if isinstance(decision, DialogueAnswer):
                self.complete()
                return decision.text
            if not isinstance(decision, ReadDecision):
                raise ValueError("Unknown dialogue decision")
            intent = decision.intent
            self.accept(intent)
            if intent.capability is DialogueRead.MEMORY:
                result = await read_memory(intent.values)
            elif intent.capability is DialogueRead.MEMORY_NOTE:
                assert write_memory_note is not None
                result = await write_memory_note(intent.values)
            elif intent.capability is DialogueRead.PUBLIC_NAME:
                result = await read_public_name(intent.values)
            elif intent.capability is DialogueRead.SANDBOX_EXEC:
                assert run_sandbox is not None
                result = await run_sandbox(intent.values)
            else:
                raise ValueError("Unsupported personal dialogue capability")
            outcome = ReadOutcome(intent, result)
            self.observe(outcome)
            if on_observation is not None:
                on_observation(intent.capability.value, result["status"])
            provider.observe(outcome, decision.assistant_content)
        raise ValueError("Dialogue turn already finished")
