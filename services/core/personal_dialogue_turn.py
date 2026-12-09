"""State of one bounded personal dialogue, independent of any model protocol.

The closed read capabilities here are the existing personal-memory and
published-name lookups. They cannot be used to register commands or grant
new capabilities. Arguments and returned evidence live only in the turn.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import json
import re


class DialogueRead(str, Enum):
    MEMORY = "recall_personal_memory"
    PUBLIC_NAME = "search_public_name"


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


@dataclass(slots=True)
class PersonalDialogueTurn:
    """Validate model decisions, pair read observations, and enforce turn bounds."""

    available: tuple[DialogueRead, ...]
    _offered: tuple[DialogueRead, ...] = field(init=False)
    _seen: set[str] = field(default_factory=set, init=False)
    _pending: ReadIntent | None = field(default=None, init=False)
    outcomes: list[ReadOutcome] = field(default_factory=list, init=False)
    finished: bool = field(default=False, init=False)

    def __post_init__(self):
        if (not self.available or any(not isinstance(cap, DialogueRead) for cap in self.available)
                or len(set(self.available)) != len(self.available)):
            raise ValueError("Invalid personal dialogue read set")
        self._offered = self.available

    @property
    def offered(self):
        return self._offered

    def accept(self, intent: ReadIntent) -> None:
        if self.finished or self._pending is not None:
            raise ValueError("Dialogue cannot accept another read")
        if (not isinstance(intent.capability, DialogueRead) or intent.capability not in self.available
                or intent.call_id in self._seen
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", intent.call_id)):
            raise ValueError("Unregistered or invalid personal read")
        self._seen.add(intent.call_id)
        self._pending = intent

    def observe(self, outcome: ReadOutcome) -> None:
        if self._pending is None or outcome.intent != self._pending:
            raise ValueError("Observation must match the pending read")
        if outcome.result.get("status") not in {"ok", "empty", "unavailable", "denied"}:
            raise ValueError("Invalid personal read observation")
        self.outcomes.append(outcome)
        self._pending = None
        if outcome.intent.capability is DialogueRead.MEMORY:
            # Private recall can never produce a subsequent external lookup.
            self._offered = (DialogueRead.MEMORY,)
            self.available = self._offered if len(self.outcomes) < 2 else ()
        else:
            self.available = ()

    def complete(self) -> None:
        if self.finished or self._pending is not None:
            raise ValueError("Cannot finish with an unresolved read")
        self.finished = True

    async def run(self, provider, *, read_memory, read_public_name, on_observation=None):
        """Own the actual decide → read → observe → decide lifecycle.

        Only the two existing read capabilities can be dispatched. The caller
        supplies their already-authorized implementations, not a tool registry
        or command executor. Model protocol details belong to the provider.
        """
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
            else:
                result = await read_public_name(intent.values)
            outcome = ReadOutcome(intent, result)
            self.observe(outcome)
            if on_observation is not None:
                on_observation(intent.capability.value, result["status"])
            provider.observe(outcome, decision.assistant_content)
        raise ValueError("Dialogue turn already finished")
