"""The agent event store: every turn and every step inside it, in SQLite.

A turn records each assistant message the model produced, each tool call as it
starts and as it finishes, and the turn's final answer. Replaying those events
rebuilds the conversation up to where the turn stopped, so a turn cut off by a
restart, or background work that gave way to the owner, continues without
repeating a tool call that already finished.
"""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from angela.infra import clock
from angela.infra.db import Database

TRACE_RESULT_CHARS = 1500

INTERRUPTED = ("Not run again: this action had already started when Angela restarted, and its result is "
               "unknown. Tell the owner it may or may not have happened, and ask before trying it again.")


@dataclass(frozen=True, slots=True)
class Turn:
    id: str
    kind: str
    platform: str
    request: dict[str, Any]
    task_id: int | None
    status: str
    started_at: datetime


@dataclass(slots=True)
class Replay:
    """The state of a turn rebuilt from its events."""

    messages: list[dict[str, Any]] = field(default_factory=list)
    # Tool calls of the last assistant message that have no result yet: id -> (name, arguments, started).
    open_calls: dict[str, tuple[str, dict[str, Any], bool]] = field(default_factory=dict)
    steps: int = 0
    final: dict[str, Any] | None = None


def _turn(row) -> Turn:
    return Turn(row["id"], row["kind"], row["platform"], json.loads(row["request"]), row["task_id"],
                row["status"], clock.parse(row["started_at"]))


class EventStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    # ---- turns ------------------------------------------------------------
    def start(self, kind: str, platform: str, request: dict[str, Any], *, task_id: int | None = None) -> Turn:
        now = clock.iso(clock.utcnow())
        turn_id = uuid.uuid4().hex[:16]
        self.db.execute(
            "INSERT INTO turns (id, kind, platform, request, task_id, status, started_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, 'running', ?, ?)",
            (turn_id, kind, platform, json.dumps(request, ensure_ascii=False), task_id, now, now))
        return self.turn(turn_id)

    def turn(self, turn_id: str) -> Turn:
        row = self.db.one("SELECT * FROM turns WHERE id = ?", (turn_id,))
        if row is None:
            raise KeyError(turn_id)
        return _turn(row)

    def running(self, kind: str) -> list[Turn]:
        rows = self.db.all("SELECT * FROM turns WHERE status = 'running' AND kind = ? ORDER BY started_at", (kind,))
        return [_turn(row) for row in rows]

    def running_for_task(self, task_id: int) -> Turn | None:
        row = self.db.one("SELECT * FROM turns WHERE status = 'running' AND task_id = ? ORDER BY started_at DESC",
                          (task_id,))
        return _turn(row) if row else None

    def finish(self, turn_id: str, status: str, *, reported: bool = True) -> None:
        self.db.execute("UPDATE turns SET status = ?, reported = ?, updated_at = ? WHERE id = ?",
                        (status, 1 if reported else 0, clock.iso(clock.utcnow()), turn_id))

    def unreported(self) -> list[Turn]:
        rows = self.db.all("SELECT * FROM turns WHERE status = 'interrupted' AND reported = 0 ORDER BY started_at")
        return [_turn(row) for row in rows]

    def mark_reported(self, turn_ids: list[str]) -> None:
        for turn_id in turn_ids:
            self.db.execute("UPDATE turns SET reported = 1 WHERE id = ?", (turn_id,))

    def interrupted_actions(self, turn_id: str) -> list[str]:
        """Names of side-effect tools that started in this turn and never finished."""
        replay = self.replay(turn_id)
        return [name for name, _, started in replay.open_calls.values() if started]

    # ---- events -----------------------------------------------------------
    def add(self, turn_id: str, kind: str, payload: Any, *, call_id: str = "", name: str = "") -> None:
        now = clock.iso(clock.utcnow())
        self.db.execute("INSERT INTO events (turn_id, type, call_id, name, payload, at) VALUES (?, ?, ?, ?, ?, ?)",
                        (turn_id, kind, call_id, name, json.dumps(payload, ensure_ascii=False), now))
        self.db.execute("UPDATE turns SET updated_at = ? WHERE id = ?", (now, turn_id))

    def replay(self, turn_id: str) -> Replay:
        state = Replay()
        for row in self.db.all("SELECT * FROM events WHERE turn_id = ? ORDER BY id", (turn_id,)):
            payload = json.loads(row["payload"])
            if row["type"] == "model":
                state.messages.append(payload)
                state.steps += 1
                state.open_calls = {
                    call["id"]: (call["function"]["name"], _arguments(call), False)
                    for call in payload.get("tool_calls") or ()}
            elif row["type"] == "tool_start" and row["call_id"] in state.open_calls:
                name, arguments, _ = state.open_calls[row["call_id"]]
                state.open_calls[row["call_id"]] = (name, arguments, True)
            elif row["type"] == "tool_result":
                state.messages.append({"role": "tool", "tool_call_id": row["call_id"], "content": payload})
                state.open_calls.pop(row["call_id"], None)
            elif row["type"] == "final":
                state.final = payload
        return state

    def trace(self, turn_id: str, final_tool: str = "respond") -> list[dict[str, Any]]:
        """The tool work of a finished turn, for later prompts: no final call, long results shortened."""
        messages: list[dict[str, Any]] = []
        dropped: set[str] = set()
        for message in self.replay(turn_id).messages:
            if message["role"] == "assistant":
                calls = []
                for call in message.get("tool_calls") or ():
                    if call["function"]["name"] == final_tool:
                        dropped.add(call["id"])
                    else:
                        calls.append(call)
                if calls:
                    messages.append({"role": "assistant", "content": message.get("content"), "tool_calls": calls})
            elif message["tool_call_id"] not in dropped:
                content = str(message["content"])
                if len(content) > TRACE_RESULT_CHARS:
                    content = content[:TRACE_RESULT_CHARS] + f"\n[... {len(content) - TRACE_RESULT_CHARS} more characters]"
                messages.append({**message, "content": content})
        return messages


def _arguments(call: dict[str, Any]) -> dict[str, Any]:
    raw = call.get("function", {}).get("arguments") or "{}"
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except json.JSONDecodeError:
        return {"_invalid_json": raw}
    return value if isinstance(value, dict) else {"_invalid_json": raw}


@dataclass(slots=True)
class Journal:
    """Writes one turn's steps as they happen."""

    store: EventStore
    turn_id: str

    def replay(self) -> Replay:
        return self.store.replay(self.turn_id)

    def model(self, message: dict[str, Any]) -> None:
        self.store.add(self.turn_id, "model", message)

    def tool_started(self, call_id: str, name: str) -> None:
        self.store.add(self.turn_id, "tool_start", None, call_id=call_id, name=name)

    def tool_finished(self, call_id: str, name: str, content: str) -> None:
        self.store.add(self.turn_id, "tool_result", content, call_id=call_id, name=name)

    def final(self, arguments: dict[str, Any]) -> None:
        self.store.add(self.turn_id, "final", arguments)
