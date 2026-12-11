"""Persistent state for Angela's own time: scheduled tasks, thoughts and outreach."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from angela.infra import clock
from angela.infra.db import Database

KINDS = ("reminder", "research", "reflection", "glance")
SYSTEM_KINDS = ("reflection", "glance")


@dataclass(frozen=True, slots=True)
class ScheduledTask:
    id: int
    kind: str
    text: str
    next_run_at: datetime
    interval_seconds: int | None
    created_by: str
    last_result: str

    def describe(self, zone) -> str:
        when = self.next_run_at.astimezone(zone).strftime("%Y-%m-%d %H:%M")
        repeat = f", every {self.interval_seconds // 60} min" if self.interval_seconds else ""
        return f"#{self.id} {self.kind} at {when}{repeat}: {self.text}"


def _task(row) -> ScheduledTask:
    return ScheduledTask(row["id"], row["kind"], row["text"], clock.parse(row["next_run_at"]),
                         row["interval_seconds"], row["created_by"], row["last_result"])


class MindStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    # tasks
    def add_task(self, kind: str, text: str, run_at: datetime, *, interval_seconds: int | None = None,
                 created_by: str = "owner") -> ScheduledTask:
        if kind not in KINDS:
            raise ValueError(f"unknown task kind {kind}")
        if interval_seconds is not None and interval_seconds < 60:
            raise ValueError("a repeating task needs an interval of at least one minute")
        cursor = self.db.execute(
            "INSERT INTO tasks(kind, text, next_run_at, interval_seconds, created_by, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (kind, text.strip(), clock.iso(run_at), interval_seconds, created_by, clock.iso(clock.utcnow())))
        return self.task(cursor.lastrowid)

    def task(self, task_id: int) -> ScheduledTask:
        row = self.db.one("SELECT * FROM tasks WHERE id = ?", (task_id,))
        if row is None:
            raise KeyError(task_id)
        return _task(row)

    def active_tasks(self, *, include_system: bool = False) -> list[ScheduledTask]:
        sql = "SELECT * FROM tasks WHERE active = 1"
        if not include_system:
            sql += " AND created_by != 'system'"
        return [_task(row) for row in self.db.all(sql + " ORDER BY next_run_at")]

    def due_tasks(self, now: datetime) -> list[ScheduledTask]:
        rows = self.db.all("SELECT * FROM tasks WHERE active = 1 AND next_run_at <= ? ORDER BY next_run_at",
                           (clock.iso(now),))
        return [_task(row) for row in rows]

    def next_due_at(self) -> datetime | None:
        row = self.db.one("SELECT MIN(next_run_at) AS at FROM tasks WHERE active = 1")
        return clock.parse(row["at"]) if row and row["at"] else None

    def finish_run(self, task: ScheduledTask, result: str, now: datetime) -> None:
        if task.interval_seconds:
            next_run = task.next_run_at
            step = timedelta(seconds=task.interval_seconds)
            while next_run <= now:
                next_run += step
            self.db.execute("UPDATE tasks SET next_run_at = ?, last_result = ? WHERE id = ?",
                            (clock.iso(next_run), result, task.id))
        else:
            self.db.execute("UPDATE tasks SET active = 0, last_result = ? WHERE id = ?", (result, task.id))

    def cancel_task(self, task_id: int) -> bool:
        cursor = self.db.execute("UPDATE tasks SET active = 0 WHERE id = ? AND active = 1 AND created_by != 'system'",
                                 (task_id,))
        return cursor.rowcount > 0

    def ensure_system_task(self, kind: str, minutes: int, now: datetime) -> None:
        """Keep exactly one repeating system task of this kind; minutes == 0 retires it."""
        if kind not in SYSTEM_KINDS:
            raise ValueError(f"{kind} is not a system task")
        row = self.db.one("SELECT id FROM tasks WHERE kind = ? AND created_by = 'system' AND active = 1", (kind,))
        if minutes <= 0:
            if row is not None:
                self.db.execute("UPDATE tasks SET active = 0 WHERE id = ?", (row["id"],))
        elif row is None:
            self.add_task(kind, kind, now + timedelta(minutes=minutes),
                          interval_seconds=minutes * 60, created_by="system")
        else:
            self.db.execute("UPDATE tasks SET interval_seconds = ? WHERE id = ?", (minutes * 60, row["id"]))

    # thoughts
    def add_thought(self, text: str) -> None:
        self.db.execute("INSERT INTO thoughts(text, at) VALUES (?, ?)", (text.strip(), clock.iso(clock.utcnow())))

    def recent_thoughts(self, limit: int = 5) -> list[str]:
        rows = self.db.all("SELECT text FROM thoughts ORDER BY id DESC LIMIT ?", (limit,))
        return [row["text"] for row in reversed(rows)]

    # outreach
    def record_outreach(self, text: str, at: datetime) -> None:
        self.db.execute("INSERT INTO outreach(text, at) VALUES (?, ?)", (text, clock.iso(at)))

    def outreach_since(self, since: datetime) -> int:
        row = self.db.one("SELECT COUNT(*) AS n FROM outreach WHERE at >= ?", (clock.iso(since),))
        return int(row["n"])

    def last_outreach_at(self) -> datetime | None:
        row = self.db.one("SELECT MAX(at) AS at FROM outreach")
        return clock.parse(row["at"]) if row and row["at"] else None

    # settings
    def setting(self, key: str, default: str = "") -> str:
        row = self.db.one("SELECT value FROM settings WHERE key = ?", (key,))
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        self.db.execute("INSERT INTO settings(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (key, value))
