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
# Every tool call in a transcript gets exactly one result; these stand in for calls that never ran.
NOT_RUN_BUDGET = "Not run: the tool budget for this turn was used up."
NOT_RUN_STOPPED = "Not run: the turn was stopped before this call ran."
# Message key holding the id of the event with a tool result's full text. Keys starting with "_" stay local.
RESULT_ID = "_result_id"
NOT_RUN_MISSING = "Not run: no result was recorded for this call."


def read_hint(event_id: int | None) -> str:
    if event_id is None:
        return ""
    return f"; the full result is saved: read_full(source='tool_result', id={event_id})"


def pair_tool_calls(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Give every assistant tool call exactly one result right after it, in call order, and drop results
    nobody asked for.

    OpenAI-compatible servers reject a transcript where a call has no result, or a result has no call.
    """
    out: list[dict[str, Any]] = []
    calls: list[str] = []  # call ids of the latest assistant message, in order
    results: dict[str, dict[str, Any]] = {}

    def close() -> None:
        for call_id in calls:
            out.append(results.get(call_id) or {"role": "tool", "tool_call_id": call_id, "content": NOT_RUN_MISSING})
        calls.clear()
        results.clear()

    for message in messages:
        role = message.get("role")
        if role == "tool":
            call_id = message.get("tool_call_id")
            if call_id in calls and call_id not in results:
                results[call_id] = message
            continue  # an orphan or repeated result: its call is not waiting for one
        close()
        if role == "assistant" and message.get("tool_calls"):
            unique = []
            for call in message["tool_calls"]:
                if call["id"] not in calls:
                    calls.append(call["id"])
                    unique.append(call)
            if len(unique) != len(message["tool_calls"]):
                message = {**message, "tool_calls": unique}
        out.append(message)
    close()
    return out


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
        if status != "completed":
            self.close_open_calls(turn_id)
        self.db.execute("UPDATE turns SET status = ?, reported = ?, updated_at = ? WHERE id = ?",
                        (status, 1 if reported else 0, clock.iso(clock.utcnow()), turn_id))

    def unreported(self) -> list[Turn]:
        rows = self.db.all("SELECT * FROM turns WHERE status = 'interrupted' AND reported = 0 ORDER BY started_at")
        return [_turn(row) for row in rows]

    def mark_reported(self, turn_ids: list[str]) -> None:
        for turn_id in turn_ids:
            self.db.execute("UPDATE turns SET reported = 1 WHERE id = ?", (turn_id,))

    def close_open_calls(self, turn_id: str) -> None:
        """A turn that ends early still answers every call it made, so its transcript stays valid."""
        for call_id, (name, _, started) in self.replay(turn_id).open_calls.items():
            self.add(turn_id, "tool_result", INTERRUPTED if started else NOT_RUN_STOPPED, call_id=call_id, name=name)

    def interrupted_actions(self, turn_id: str) -> list[str]:
        """Names of side-effect tools that started in this turn and never finished."""
        replay = self.replay(turn_id)
        closed = [row["name"] for row in self.db.all(
            "SELECT name FROM events WHERE turn_id = ? AND type = 'tool_result' AND payload = ? ORDER BY id",
            (turn_id, json.dumps(INTERRUPTED, ensure_ascii=False)))]
        return closed + [name for name, _, started in replay.open_calls.values() if started]

    # ---- events -----------------------------------------------------------
    def add(self, turn_id: str, kind: str, payload: Any, *, call_id: str = "", name: str = "") -> int:
        now = clock.iso(clock.utcnow())
        cursor = self.db.execute("INSERT INTO events (turn_id, type, call_id, name, payload, at) VALUES (?, ?, ?, ?, ?, ?)",
                        (turn_id, kind, call_id, name, json.dumps(payload, ensure_ascii=False), now))
        self.db.execute("UPDATE turns SET updated_at = ? WHERE id = ?", (now, turn_id))
        return int(cursor.lastrowid)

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
                # The event's own id travels with the message ("_" keys are never sent), because call ids
                # repeat across steps and turns on some servers and cannot find the right result.
                state.messages.append({"role": "tool", "tool_call_id": row["call_id"], "content": payload,
                                       RESULT_ID: int(row["id"])})
                state.open_calls.pop(row["call_id"], None)
            elif row["type"] == "final":
                state.final = payload
        return state

    def trace(self, turn_id: str, final_tool: str = "respond") -> list[dict[str, Any]]:
        """The tool work of a finished turn, for later prompts: no final call, long results shortened."""
        messages: list[dict[str, Any]] = []
        dropped: set[str] = set()
        replay = self.replay(turn_id)
        for message in replay.messages:
            if message["role"] == "assistant":
                calls = []
                for call in message.get("tool_calls") or ():
                    if call["function"]["name"] in {final_tool, "end_turn", "end_wake", "send_message"}:
                        dropped.add(call["id"])
                    else:
                        dropped.discard(call["id"])
                        calls.append(call)
                if calls:
                    messages.append({"role": "assistant", "content": message.get("content"), "tool_calls": calls})
            elif message["tool_call_id"] not in dropped:
                content = str(message["content"])
                if len(content) > TRACE_RESULT_CHARS:
                    hint = read_hint(message.get(RESULT_ID))
                    content = (content[:TRACE_RESULT_CHARS]
                               + f"\n[... {len(content) - TRACE_RESULT_CHARS} more characters{hint}]")
                messages.append({**message, "content": content})
        return pair_tool_calls(messages)

    # ---- looking up old results ----------------------------------------------------
    def task_final(self, task_id: int) -> dict[str, Any]:
        """The last completed final call, including how to read a saved draft on retry."""
        row = self.db.one("SELECT e.payload FROM turns t JOIN events e ON e.turn_id = t.id "
                          "WHERE t.task_id = ? AND t.status = 'completed' AND e.type = 'final' "
                          "ORDER BY e.id DESC LIMIT 1", (task_id,))
        return json.loads(row["payload"]) if row else {}

    def result(self, event_id: int) -> tuple[str, str, str] | None:
        """(tool name, time, full text) of one recorded tool result."""
        row = self.db.one("SELECT name, at, payload FROM events WHERE id = ? AND type = 'tool_result'", (event_id,))
        return (row["name"], row["at"], str(json.loads(row["payload"]))) if row else None

    def search_results(self, terms: list[str], limit: int = 10) -> list[tuple[int, str, str, str]]:
        """Recorded tool results that contain every term, newest first: (event id, tool, time, full text)."""
        terms = [term.strip() for term in terms if term.strip()][:5]
        if not terms:
            return []
        where = " AND ".join("payload LIKE ? ESCAPE '\\'" for _ in terms)
        values = [f"%{_escape(json.dumps(term, ensure_ascii=False)[1:-1])}%" for term in terms]
        rows = self.db.all(f"SELECT id, name, at, payload FROM events WHERE type = 'tool_result' AND {where}"
                           " ORDER BY id DESC LIMIT ?", (*values, limit))
        return [(int(row["id"]), row["name"], row["at"], str(json.loads(row["payload"]))) for row in rows]


def _escape(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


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

    def tool_finished(self, call_id: str, name: str, content: str) -> int:
        return self.store.add(self.turn_id, "tool_result", content, call_id=call_id, name=name)

    def final(self, arguments: dict[str, Any]) -> None:
        self.store.add(self.turn_id, "final", arguments)
