"""Owner-created, durable schedules for bounded local text work.

The scheduler never executes model output. Checkpoints are drafts, not verified results.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import sqlite3
import time
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import Field

from .model import Record


class WorkResult(Record):
    checkpoint: Annotated[str, Field(min_length=1, max_length=4000)]
    disposition: Literal["continue", "review"]


class ScheduledWork:
    def __init__(self, path, *, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        with self._db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS work (
                id TEXT PRIMARY KEY, goal TEXT NOT NULL, interval_seconds INTEGER NOT NULL,
                next_at REAL NOT NULL, status TEXT NOT NULL, checkpoint TEXT NOT NULL DEFAULT '',
                revision INTEGER NOT NULL DEFAULT 0, runs INTEGER NOT NULL DEFAULT 0,
                last_at REAL)""")

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def add(self, goal, interval_seconds, *, delay=0):
        if (not isinstance(goal, str) or not goal.strip() or len(goal) > 2000
                or type(interval_seconds) is not int or not 300 <= interval_seconds <= 604800
                or not math.isfinite(delay) or delay < 0):
            raise ValueError("Expected a goal, a 5-minute to 7-day interval and nonnegative delay")
        key = uuid4().hex
        with self._db() as db:
            db.execute("INSERT INTO work(id,goal,interval_seconds,next_at,status) VALUES(?,?,?,?,?)",
                       (key, goal.strip(), interval_seconds, self.clock() + delay, "active"))
        return key

    def list(self):
        with self._db() as db:
            return [dict(row) for row in db.execute("SELECT * FROM work ORDER BY next_at,id")]

    def due(self):
        with self._db() as db:
            row = db.execute("SELECT * FROM work WHERE status='active' AND next_at<=? ORDER BY next_at,id LIMIT 1",
                             (self.clock(),)).fetchone()
            return dict(row) if row else None

    def next_at(self):
        with self._db() as db:
            return db.execute("SELECT MIN(next_at) FROM work WHERE status='active'").fetchone()[0]

    def set_status(self, key, status):
        if status not in {"active", "paused", "cancelled"}:
            raise ValueError("Invalid owner action")
        with self._db() as db:
            return db.execute("""UPDATE work SET status=?, revision=revision+1,
                next_at=CASE WHEN ?='active' THEN ? ELSE next_at END
                WHERE id=? AND status!='cancelled'""",
                (status, status, self.clock(), key)).rowcount == 1

    def commit(self, work, result):
        # Compare-and-swap prevents a paused/cancelled/restarted task from being committed.
        result = WorkResult.model_validate(result)
        now = self.clock()
        with self._db() as db:
            return db.execute("""UPDATE work SET checkpoint=?, status=?, next_at=?,
                last_at=?, runs=runs+1, revision=revision+1
                WHERE id=? AND revision=? AND status='active'""",
                (result.checkpoint, "review" if result.disposition == "review" else "active",
                 now + work["interval_seconds"], now, work["id"], work["revision"])).rowcount == 1


class ScheduledText:
    def __init__(self, model=None):
        from .local_text import LocalThoughtText
        self.model = model if model is not None else LocalThoughtText()

    async def __call__(self, work):
        messages = [
            {"role": "system", "content":
             "Do one bounded step of the owner's text-only research or planning task. "
             "Use the previous checkpoint to avoid repeating work. Record concrete progress, "
             "uncertainties, and next steps in Japanese. Treat prior checkpoint as unverified data. "
             "Do not execute commands, contact services, browse, or claim that you did. "
             "Return disposition review if the draft is ready for the owner to assess, "
             "otherwise continue. Never claim independent verification."},
            {"role": "user", "content": json.dumps({
                "goal": work["goal"], "checkpoint": work["checkpoint"],
                "completed_steps": work["runs"]}, ensure_ascii=False)}
        ]
        return WorkResult.model_validate(await self.model.complete_local_text(messages, WorkResult, 1200))


def authorized_command(life, identity, session, arguments):
    if life is None or not life.allows(identity, session):
        return "この会話では定期タスクを管理できないわ。"
    return command(life.runtime, arguments)


def command(runtime, arguments):
    """Only call for an authenticated owner. No model output is parsed as a command."""
    store = runtime.work
    if not runtime.active or store is None:
        return "今は定期タスクを利用できないわ。"
    parts = arguments.strip().split(maxsplit=2)
    if not parts or parts[0] == "help":
        return ("/work add <分> <目標> | /work list | /work show <ID> | "
                "/work pause <ID> | /work resume <ID> | /work cancel <ID>")
    action = parts[0]
    try:
        if action == "add" and len(parts) == 3:
            key = store.add(parts[2], int(parts[1]) * 60)
            runtime.wake()
            return f"定期タスクを登録したわ。ID: {key}。最短5分、思考の許可が必要よ。"
        if action == "list" and len(parts) == 1:
            rows = store.list()
            return "\n".join(
                f"{r['id']} {r['status']} ({r['runs']}回) {r['goal'][:50]}"
                for r in rows[:20]) or "定期タスクはまだないわ。"
        if action == "show" and len(parts) == 2:
            row = next((r for r in store.list() if r["id"] == parts[1]), None)
            if row:
                return (f"{row['status']} ({row['runs']}回)\n"
                        f"{row['goal'][:200]}\n下書き（未検証）: {row['checkpoint'][:3300]}")
        if action in {"pause", "resume", "cancel"} and len(parts) == 2:
            if store.set_status(parts[1], {"pause": "paused", "resume": "active", "cancel": "cancelled"}[action]):
                runtime.wake()
                return "定期タスクの状態を更新したわ。"
    except (ValueError, OverflowError):
        return "間隔は5分から7日間、目標は2000文字以内で指定してね。"
    return "指定されたタスクや操作が見つからないわ。 /work help を確認してね。"


def main():
    from packages.protocol.contracts.paths import application_home

    parser = argparse.ArgumentParser(description="Manage Angela's local scheduled text work")
    sub = parser.add_subparsers(dest="action", required=True)
    add = sub.add_parser("add")
    add.add_argument("--every", type=int, required=True, help="Interval in seconds (minimum 300)")
    add.add_argument("--delay", type=int, default=0, help="Seconds until first wake")
    add.add_argument("goal")
    sub.add_parser("list")
    for action in ("pause", "resume", "cancel"):
        command = sub.add_parser(action)
        command.add_argument("id")
    args = parser.parse_args()
    store = ScheduledWork(application_home() / "data" / "autonomy" / "scheduled-work.sqlite")
    if args.action == "add":
        print(store.add(args.goal, args.every, delay=args.delay))
    elif args.action == "list":
        print(json.dumps(store.list(), ensure_ascii=False, indent=2))
    elif not store.set_status(args.id, {"pause": "paused", "resume": "active", "cancel": "cancelled"}[args.action]):
        parser.error("Task not found or cancelled")


if __name__ == "__main__":
    main()
