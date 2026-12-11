"""Deliver validated desktop events to the observers of one authenticated session."""
from __future__ import annotations

import json
import math
from collections.abc import Awaitable, Callable

from packages.protocol.contracts.tool_limits import TOOL_FRAME_BYTES as MAX_FRAME_BYTES
from packages.protocol.events import validate_event

_ORDINARY_FRAME_BYTES = 64 * 1024
Event = dict
Subscriber = Callable[[Event], Awaitable[None]]


def _message_limit(event: Event) -> int:
    kind, payload = event["type"], event["payload"]
    if kind in {"tool.request", "tool.approval_requested"} and payload.get("name") == "write_file":
        return MAX_FRAME_BYTES
    if kind == "agent.awaiting_approval" and payload.get("preview", {}).get("name") == "write_file":
        return MAX_FRAME_BYTES
    return _ORDINARY_FRAME_BYTES


def encode_message(event: Event) -> str:
    validate_event(event)
    text = json.dumps(event, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    if len(text.encode("utf-8")) > _message_limit(event):
        raise ValueError("Desktop event exceeds the message limit")
    return text


def decode_message(text: str) -> Event:
    if not isinstance(text, str):
        raise ValueError("Expected a bounded UTF-8 text message")
    size = len(text.encode("utf-8"))
    if size > MAX_FRAME_BYTES:
        raise ValueError("Expected a bounded UTF-8 text message")
    event = json.loads(text, object_pairs_hook=_unique_fields,
                       parse_float=_finite_number, parse_constant=_finite_number)
    validate_event(event)
    if size > _message_limit(event):
        raise ValueError("Desktop event exceeds the message limit")
    return event


def encode_event(event: Event) -> bytes:
    """Encode a frame for the original JSON Lines transport."""
    frame = encode_message(event).encode("utf-8") + b"\n"
    if len(frame) > MAX_FRAME_BYTES:
        raise ValueError("Desktop event exceeds the frame limit")
    return frame


def decode_event(frame: bytes) -> Event:
    if not frame.endswith(b"\n") or len(frame) > MAX_FRAME_BYTES:
        raise ValueError("Invalid JSON Lines frame")
    return decode_message(frame.decode("utf-8"))


def _unique_fields(pairs: list) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate desktop event field")
    return fields


def _finite_number(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite desktop event number")
    return number


class EventBus:
    """Observe local changes in publication order, with backpressure from each consumer."""

    def __init__(self) -> None:
        self._subscribers: list[Subscriber] = []

    def subscribe(self, subscriber: Subscriber) -> None:
        if subscriber not in self._subscribers:
            self._subscribers.append(subscriber)

    async def publish(self, event_type: str, **payload) -> None:
        event = {"type": event_type, "payload": payload}
        validate_event(event)
        for subscriber in tuple(self._subscribers):
            await subscriber(event)
