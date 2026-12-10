"""Owner-facing view of the two schedulers.

The facade never transfers an orchestrator grant to Core or constructs tool
arguments from chat. Only named status reads go through authenticated IPC.
Unconfirmed text proposals are deliberately ephemeral and single-use.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import re
import sqlite3
from uuid import uuid4
from weakref import WeakKeyDictionary

from .personal_agenda import local_entries, legacy_entries, reflection_entry

_GOAL_ID = re.compile(r"(local|task):([0-9a-f]{32})\Z")
_THOUGHT_ID = re.compile(r"thought:(note-[0-9a-f]{32})\Z")
_PROPOSAL_ID = re.compile(r"[0-9a-f]{32}\Z")
_TTL = 300
_MAX_PENDING = 8
_MAX_GOAL = 2000
_MINUTES = (5, 7 * 24 * 60)

_HELP = (
    "/goals list · /goals show <local:ID|thought:ID|task:ID>\n"
    "/goals propose <分> <研究・計画の目標>\n"
    "/goals confirm <確認ID> · /goals decline <確認ID>\n"
    "/goals pause|resume|cancel <local:ID> · /goals cancel <thought:ID>\n"
    "既存の開発タスクの操作・承認は従来の /task を使ってね。"
)

# These are explicit scheduling requests, not intent detection across arbitrary
# conversation. The original owner-authored goal is retained as data, not a
# command. No automatic tool permission is inferred.
_ZH = re.compile(
    r"(?:請|请|幫我|帮我)?\s*每(?:隔)?\s*([0-9]{1,5})?\s*"
    r"(分鐘|分钟|小時|小时|天)\s*(?:研究|思考|學習|学习|規劃|规划)\s*(.+)"
)
_JA = re.compile(
    r"([0-9]{1,5})\s*(分|時間|日)ごとに\s*(.+?)を(?:研究|考察|勉強|検討|計画)"
    r"(?:して(?:ね|ください)?|する)"
)
_EN = re.compile(
    r"(?:please\s+)?every\s+(?:([0-9]{1,5})\s+)?"
    r"(minutes?|hours?|days?)\s+(?:research|study|think about|plan)\s+(.+)", re.I
)


@dataclass(frozen=True)
class Proposal:
    goal: str
    minutes: int
    expires_at: float


_pending_by_runtime: WeakKeyDictionary = WeakKeyDictionary()


def _validate(goal: str, minutes: int) -> tuple[str, int]:
    goal = goal.strip()
    if (not goal or len(goal) > _MAX_GOAL or not goal.isprintable()
            or type(minutes) is not int or not _MINUTES[0] <= minutes <= _MINUTES[1]):
        raise ValueError("Invalid local text schedule")
    return goal, minutes


def natural_request(text: str) -> tuple[str, int] | None:
    """Return an explicit recurring text request or None for normal chat."""
    clean = text.strip().rstrip("。.!！")
    match = _ZH.fullmatch(clean)
    if match:
        quantity, unit, goal = match.groups()
        scale = {"分鐘": 1, "分钟": 1, "小時": 60, "小时": 60, "天": 1440}[unit]
        return goal.strip(), int(quantity or 1) * scale
    match = _JA.fullmatch(clean)
    if match:
        quantity, unit, goal = match.groups()
        return goal.strip(), int(quantity) * {"分": 1, "時間": 60, "日": 1440}[unit]
    match = _EN.fullmatch(clean)
    if match:
        quantity, unit, goal = match.groups()
        return goal.strip(), int(quantity or 1) * {"minute": 1, "hour": 60, "day": 1440}[unit.lower().rstrip("s")]
    return None


def _pending(runtime):
    rows = _pending_by_runtime.setdefault(runtime, {})
    now = runtime.clock()
    for key in tuple(rows):
        if rows[key].expires_at <= now:
            del rows[key]
    return rows


def _propose(runtime, goal, minutes):
    try:
        goal, minutes = _validate(goal, minutes)
    except ValueError:
        return "5分から7日間までの間隔と、2000文字以内の目標を指定してね。"
    rows = _pending(runtime)
    if len(rows) >= _MAX_PENDING:
        return "確認待ちの提案が多いわ。先に確認するか、5分後にもう一度お願い。"
    key = uuid4().hex
    rows[key] = Proposal(goal, minutes, runtime.clock() + _TTL)
    return (f"定期的な文章だけの作業を提案するわ。\n目標: {goal}\n間隔: {minutes}分\n"
            "最初は次の利用可能な時刻に実行するよ。外部操作や独立した検証は行わないわ。\n"
            f"まだ登録していないわ。5分以内に /goals confirm {key} で確認、"
            f"/goals decline {key} で取り消してね。")


def _decide(runtime, verb, key):
    if not _PROPOSAL_ID.fullmatch(key):
        return "有効な確認IDを指定してね。"
    proposal = _pending(runtime).pop(key, None)
    if proposal is None:
        return "確認IDは無効か、期限切れ、使用済みよ。もう一度提案してね。"
    if verb == "decline":
        return "定期作業の提案を取り消したわ。"
    # Consume before creating so an uncertain failure cannot duplicate a task.
    # Confirmations themselves do not survive a process restart.
    try:
        task = runtime.work.add(proposal.goal, proposal.minutes * 60)
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        return "登録を確認できなかったわ。/goals list を先に確認してね。"
    runtime.wake()
    return f"定期作業を登録したわ。local:{task}"


def _short(value, limit=200):
    return " ".join(str(value).split())[:limit]


async def _ipc_read(operation, call, **fields):
    if operation not in {"list", "show"}:
        raise ValueError("Only read-only task status is available here")
    if call is None:
        # Import lazily so the text-only UI can operate without the daemon.
        from services.orchestrator.ipc import request
        call = request
    async with asyncio.timeout(3):
        return await call(operation, **fields)


def _due(at):
    return datetime.fromtimestamp(at, timezone.utc).isoformat(timespec="minutes") if at is not None else "—"


def _entry_line(entry):
    count = f" · {entry.runs} runs" if entry.runs is not None else ""
    kind = f" · {entry.kind}" if entry.kind else ""
    next_at = f" · next {_due(entry.next_at)}" if entry.next_at is not None else ""
    return f"{entry.id} · {entry.origin} · {entry.state}{kind}{count}{next_at} · {entry.summary}"


async def _list(runtime, call, *, include_local_notes=False):
    entries = local_entries(runtime.work, getattr(runtime, "store", None),
                            include_local_notes=include_local_notes)
    lines = ["Personal agenda (owner and self-originated items)"]
    for entry in entries[:30]:
        lines.append(_entry_line(entry))
    if len(entries) > 30:
        lines.append(f"Showing 30 of {len(entries)} projected items.")
    if not entries:
        lines.append("No personal items.")
    lines.append("Existing development tasks (separate service)")
    try:
        tasks = await _ipc_read("list", call, limit=10)
    except (ImportError, OSError, ValueError, TimeoutError):
        lines.append("サービスに接続できなかったわ。")
    else:
        lines.extend(f"{entry.id} · {entry.state} · {entry.summary}" for entry in legacy_entries(tasks))
        if not tasks:
            lines.append("No development tasks.")
    return "\n".join(lines)


async def _show(runtime, kind, key, call):
    if kind == "local":
        row = next((r for r in runtime.work.list() if r["id"] == key), None)
        if row is not None:
            return (f"local:{key} · {_short(row['status'], 30)} · {row['runs']}回\n"
                    f"Type: {row.get('kind', 'research')} · Next: {_due(row['next_at'] if row['status'] == 'active' else None)}\n"
                    f"{_short(row['goal'])}\n下書き（未検証）: {row['checkpoint'][:3000]}")
        return "その文章作業は見つからなかったわ。"
    try:
        row = await _ipc_read("show", call, task_id=key)
    except (ImportError, OSError, ValueError, TimeoutError):
        return "そのタスクの状態を確認できなかったわ。"
    # No source excerpts, grant parameters, pending approvals, notes, execution
    # results, or other private file material is projected via this facade.
    progress = row.get("progress", {})
    return (f"task:{key} · {_short(row['state'], 30)}\n{_short(row['goal'])}\n"
            f"作業項目: {progress.get('finished', 0)}/{progress.get('total', 0)}")


async def authorized_dispatch(life, identity, session, text, *, call=None) -> str | None:
    """Dispatch a verified owner's UI request. Normal conversation returns None."""
    words = text.strip().split(maxsplit=2)
    command = bool(words and words[0].split("@", 1)[0].casefold() == "/goals")
    if not life or not life.allows(identity, session):
        return "この会話では目標を管理できないわ。" if command else None
    proposal = None if command else natural_request(text)
    if not command and proposal is None:
        return None
    runtime = life.runtime
    if not runtime.active or runtime.work is None:
        return "今は目標の管理を利用できないわ。"
    if proposal is not None:
        return _propose(runtime, *proposal)
    if len(words) == 1 or words == [words[0], "help"]:
        return _HELP
    verb = words[1].casefold()
    value = words[2] if len(words) == 3 else ""
    if verb == "list" and not value:
        return await _list(runtime, call, include_local_notes=identity.key == "desktop:local")
    if verb == "propose":
        parts = value.split(maxsplit=1)
        if len(parts) == 2 and re.fullmatch(r"[0-9]{1,5}", parts[0]):
            return _propose(runtime, parts[1], int(parts[0]))
    if verb in {"confirm", "decline"}:
        return _decide(runtime, verb, value)
    thought = _THOUGHT_ID.fullmatch(value)
    if thought and verb == "show":
        store = getattr(runtime, "store", None)
        note = store.open_followup_record(thought.group(1)) if store is not None else None
        if note is None:
            return "Open reflection not found."
        entry = reflection_entry(note, store, include_local_notes=identity.key == "desktop:local")
        return _entry_line(entry) + "\nReflection awaiting review; not a verified completed task."
    if thought and verb == "cancel":
        store = getattr(runtime, "store", None)
        if store is not None and store.dismiss_followup(thought.group(1)):
            runtime.wake()
            return "Reflection review closed. The source note remains."
        return "Open reflection not found."
    match = _GOAL_ID.fullmatch(value)
    if match:
        kind, key = match.groups()
        if verb == "show":
            return await _show(runtime, kind, key, call)
        if verb in {"pause", "resume", "cancel"} and kind == "local":
            status = {"pause": "paused", "resume": "active", "cancel": "cancelled"}[verb]
            if runtime.work.set_status(key, status):
                runtime.wake()
                return "文章作業の状態を更新したわ。"
            return "その文章作業は見つからないか、取り消し済みよ。"
    return _HELP
