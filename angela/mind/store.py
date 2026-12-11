"""Persistent state for Angela's own time: scheduled tasks, thoughts and outreach."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from angela.infra import clock
from angela.infra.db import Database

KINDS = ("reminder", "research", "reflection", "glance")
SYSTEM_KINDS = ("reflection", "glance")


ACTIVE = ("pending", "running", "waiting")
# Wait this long before each delivery retry; the last value repeats until a day has passed.
RETRY_MINUTES = (1, 5, 15, 60)
GIVE_UP_AFTER = timedelta(hours=24)


@dataclass(frozen=True, slots=True)
class ScheduledTask:
    id: int
    kind: str
    text: str
    next_run_at: datetime
    interval_seconds: int | None
    created_by: str
    status: str
    attempts: int
    due_at: datetime | None
    draft: str
    last_result: str
    last_error: str

    def describe(self, zone) -> str:
        when = self.next_run_at.astimezone(zone).strftime("%Y-%m-%d %H:%M")
        repeat = f", every {self.interval_seconds // 60} min" if self.interval_seconds else ""
        state = f" [{self.status}, try {self.attempts + 1}]" if self.status == "waiting" else ""
        return f"#{self.id} {self.kind} at {when}{repeat}{state}: {self.text}"


def _task(row) -> ScheduledTask:
    return ScheduledTask(row["id"], row["kind"], row["text"], clock.parse(row["next_run_at"]),
                         row["interval_seconds"], row["created_by"], row["status"], row["attempts"],
                         clock.parse(row["due_at"]) if row["due_at"] else None, row["draft"],
                         row["last_result"], row["last_error"])


def retry_delay(attempts: int) -> timedelta:
    return timedelta(minutes=RETRY_MINUTES[min(attempts, len(RETRY_MINUTES)) - 1])


class MindStore:
    """Task states: pending -> running -> completed, or -> waiting (retry later) -> ... -> failed.

    A one-time task is completed only once its message reached the owner. A repeating task
    goes back to pending for its next occurrence.
    """

    def __init__(self, db: Database) -> None:
        self.db = db
        # Called with the id of a task the owner (or Angela) cancelled, so work in progress on it stops.
        self.cancel_listeners: list[Callable[[int], None]] = []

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
        sql = "SELECT * FROM tasks WHERE status IN ('pending', 'running', 'waiting')"
        if not include_system:
            sql += " AND created_by != 'system'"
        return [_task(row) for row in self.db.all(sql + " ORDER BY next_run_at")]

    def due_tasks(self, now: datetime) -> list[ScheduledTask]:
        rows = self.db.all("SELECT * FROM tasks WHERE status IN ('pending', 'waiting') AND next_run_at <= ?"
                           " ORDER BY next_run_at", (clock.iso(now),))
        return [_task(row) for row in rows]

    def next_due_at(self) -> datetime | None:
        row = self.db.one("SELECT MIN(next_run_at) AS at FROM tasks WHERE status IN ('pending', 'waiting')")
        return clock.parse(row["at"]) if row and row["at"] else None

    def recover(self) -> int:
        """At startup: work that was running when Angela stopped is due again."""
        cursor = self.db.execute("UPDATE tasks SET status = CASE WHEN attempts > 0 THEN 'waiting' ELSE 'pending' END"
                                 " WHERE status = 'running'")
        return cursor.rowcount

    # Every change of state below is one conditional UPDATE: it applies only from the state the caller
    # expects, so a task cancelled meanwhile (or picked up by someone else) is never started or revived.
    def start(self, task: ScheduledTask, now: datetime) -> ScheduledTask | None:
        """pending/waiting -> running. None when the task was cancelled, finished or taken meanwhile."""
        cursor = self.db.execute(
            "UPDATE tasks SET status = 'running', due_at = COALESCE(due_at, next_run_at), updated_at = ?"
            " WHERE id = ? AND status IN ('pending', 'waiting')", (clock.iso(now), task.id))
        return self.task(task.id) if cursor.rowcount else None

    def is_running(self, task_id: int) -> bool:
        return self.db.one("SELECT 1 FROM tasks WHERE id = ? AND status = 'running'", (task_id,)) is not None

    def save_draft(self, task_id: int, draft: str) -> bool:
        cursor = self.db.execute("UPDATE tasks SET draft = ? WHERE id = ? AND status = 'running'", (draft, task_id))
        return cursor.rowcount > 0

    def requeue(self, task: ScheduledTask, now: datetime) -> None:
        """Background work gave way to the owner; it runs again once the owner is done."""
        self.db.execute("UPDATE tasks SET status = CASE WHEN attempts > 0 THEN 'waiting' ELSE 'pending' END,"
                        " next_run_at = ?, updated_at = ? WHERE id = ? AND status = 'running'",
                        (clock.iso(now), clock.iso(now), task.id))

    def complete(self, task: ScheduledTask, result: str, now: datetime) -> None:
        if task.interval_seconds:
            self.db.execute(
                "UPDATE tasks SET status = 'pending', next_run_at = ?, attempts = 0, due_at = NULL, draft = '',"
                " last_result = ?, last_error = '', updated_at = ? WHERE id = ? AND status = 'running'",
                (clock.iso(self._next_occurrence(task, now)), result[:500], clock.iso(now), task.id))
        else:
            self.db.execute("UPDATE tasks SET status = 'completed', last_result = ?, last_error = '', updated_at = ?"
                            " WHERE id = ? AND status = 'running'", (result[:500], clock.iso(now), task.id))

    def retry(self, task: ScheduledTask, error: str, now: datetime) -> str:
        """Delivery or work failed: wait and try again, or give up a day after the task came due."""
        task = self.task(task.id)
        if task.status != "running":
            return task.status  # cancelled meanwhile: nothing to retry
        attempts = task.attempts + 1
        due = task.due_at or task.next_run_at
        retry_at = now + retry_delay(attempts)
        if task.interval_seconds:
            following = self._next_occurrence(task, now)
            if following <= retry_at or now - due >= GIVE_UP_AFTER:
                # The next occurrence replaces this one.
                self.db.execute(
                    "UPDATE tasks SET status = 'pending', next_run_at = ?, attempts = 0, due_at = NULL, draft = '',"
                    " last_result = ?, last_error = ?, reported = 0, updated_at = ? WHERE id = ? AND status = 'running'",
                    (clock.iso(following), "missed", error[:300], clock.iso(now), task.id))
                return "missed"
        elif now - due >= GIVE_UP_AFTER:
            self.db.execute("UPDATE tasks SET status = 'failed', attempts = ?, last_error = ?, reported = 0,"
                            " updated_at = ? WHERE id = ? AND status = 'running'",
                            (attempts, error[:300], clock.iso(now), task.id))
            return "failed"
        self.db.execute("UPDATE tasks SET status = 'waiting', attempts = ?, next_run_at = ?, last_error = ?,"
                        " updated_at = ? WHERE id = ? AND status = 'running'",
                        (attempts, clock.iso(retry_at), error[:300], clock.iso(now), task.id))
        return "waiting"

    def unreported_failures(self) -> list[ScheduledTask]:
        rows = self.db.all("SELECT * FROM tasks WHERE reported = 0 AND created_by != 'system' ORDER BY updated_at")
        return [_task(row) for row in rows]

    def mark_reported(self, task_ids: list[int]) -> None:
        for task_id in task_ids:
            self.db.execute("UPDATE tasks SET reported = 1 WHERE id = ?", (task_id,))

    def _next_occurrence(self, task: ScheduledTask, now: datetime) -> datetime:
        step = timedelta(seconds=task.interval_seconds or 0)
        next_run = task.due_at or task.next_run_at
        while next_run <= now:
            next_run += step
        return next_run

    def cancel_task(self, task_id: int) -> bool:
        cursor = self.db.execute("UPDATE tasks SET status = 'cancelled', updated_at = ? WHERE id = ?"
                                 " AND created_by != 'system' AND status IN ('pending', 'running', 'waiting')",
                                 (clock.iso(clock.utcnow()), task_id))
        if cursor.rowcount:
            for listener in self.cancel_listeners:
                listener(task_id)
        return cursor.rowcount > 0

    def system_task(self, kind: str) -> ScheduledTask | None:
        row = self.db.one("SELECT * FROM tasks WHERE kind = ? AND created_by = 'system'"
                          " AND status IN ('pending', 'running', 'waiting')", (kind,))
        return _task(row) if row else None

    def move(self, task_id: int, run_at: datetime) -> None:
        self.db.execute("UPDATE tasks SET next_run_at = ? WHERE id = ?", (clock.iso(run_at), task_id))

    def ensure_system_task(self, kind: str, minutes: int, now: datetime) -> None:
        """Keep exactly one repeating system task of this kind; minutes == 0 retires it."""
        if kind not in SYSTEM_KINDS:
            raise ValueError(f"{kind} is not a system task")
        current = self.system_task(kind)
        if minutes <= 0:
            if current is not None:
                self.db.execute("UPDATE tasks SET status = 'cancelled' WHERE id = ?", (current.id,))
        elif current is None:
            self.add_task(kind, kind, now + timedelta(minutes=minutes),
                          interval_seconds=minutes * 60, created_by="system")
        else:
            self.db.execute("UPDATE tasks SET interval_seconds = ? WHERE id = ?", (minutes * 60, current.id))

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
