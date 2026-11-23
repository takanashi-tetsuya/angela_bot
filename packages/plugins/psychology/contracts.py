"""The parts of host and recall objects used by character psychology."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


class Identity(Protocol):
    @property
    def key(self) -> str: ...


class Turn(Protocol):
    role: str
    content: str
    message_id: str


class Recall(Protocol):
    context: str
    raw_result: dict[str, Any]


@dataclass(frozen=True, slots=True)
class PlannerMessage:
    role: str
    content: str


class PlannerEngine(Protocol):
    progress_streaming: bool

    async def generate_response(self, **kwargs: Any) -> str: ...
