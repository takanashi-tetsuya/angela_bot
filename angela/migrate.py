"""``angela migrate``: bring the conversation, scheduled work and the owner's words over from the old bot.

What comes over:

- the owner's conversation from the old ``recent_context.sqlite``, with its original times. A
  conversation the owner cleared there, or a message they asked it to forget, is left behind;
- scheduled work from the old ``scheduled-work.sqlite`` that is still active: reminders still in the
  future and research. Reminders whose time has passed are listed, not imported;
- every message the owner wrote, queued for Mem0 the same way as new ones, so the memory is rebuilt
  from the owner's own words (the old memory stores are not read).

The database is copied to ``data/backups`` first. Every imported row is recorded in ``imported``,
so running it again adds nothing twice. Stop Angela before running it.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from angela.config import Config
from angela.infra import clock
from angela.infra.db import Database

HISTORY_FILES = ("data/recent_context.sqlite",)
WORK_FILES = ("data/autonomy/scheduled-work.sqlite", "data/scheduled-work.sqlite")
REMINDER_KINDS = {"reminder", "dialogue_reminder"}
PLATFORMS = {"telegram", "desktop", "qq", "discord", "slack"}


@dataclass
class Report:
    backup: Path | None = None
    sources: list[str] = field(default_factory=list)
    messages: int = 0
    owner_words: int = 0
    tasks: int = 0
    already: int = 0
    skipped: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    def lines(self, dry_run: bool) -> list[str]:
        verb = "would import" if dry_run else "imported"
        out = [f"read: {source}" for source in self.sources] or ["no old data found"]
        if self.backup:
            out.append(f"backup: {self.backup}")
        out.append(f"{verb}: {self.messages} messages, {self.tasks} scheduled tasks, "
                   f"{self.owner_words} owner messages queued for memory")
        if self.already:
            out.append(f"already imported earlier: {self.already}")
        out += [f"left out: {item}" for item in self.skipped]
        out += [f"PROBLEM: {item}" for item in self.problems]
        return out


def _find(home: Path, candidates: tuple[str, ...]) -> Path | None:
    for relative in candidates:
        path = home / relative
        if path.is_file():
            return path
    return None


def _read_only(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def _tables(connection: sqlite3.Connection) -> set[str]:
    return {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _when(epoch: float | None) -> datetime:
    return datetime.fromtimestamp(float(epoch), UTC)


def _platform(scope: str) -> str:
    head = scope.split(":", 1)[0]
    return head if head in PLATFORMS else "telegram"


def backup(db: Database, config: Config) -> Path:
    folder = config.data_dir / "backups"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"angela-before-migrate-{clock.utcnow().strftime('%Y%m%d-%H%M%S')}.sqlite"
    copy = sqlite3.connect(target)
    try:
        db.conn.backup(copy)
    finally:
        copy.close()
    return target


class Importer:
    def __init__(self, db: Database, report: Report, *, dry_run: bool) -> None:
        self.db = db
        self.report = report
        self.dry_run = dry_run

    def seen(self, source: str, source_id: str) -> bool:
        return self.db.one("SELECT 1 FROM imported WHERE source = ? AND source_id = ?", (source, source_id)) is not None

    def mark(self, source: str, source_id: str, target: str) -> None:
        if not self.dry_run:
            self.db.execute("INSERT INTO imported (source, source_id, target, at) VALUES (?, ?, ?, ?)",
                            (source, source_id, target, clock.iso(clock.utcnow())))

    # ---- conversation ---------------------------------------------------------
    def history(self, path: Path) -> None:
        with _read_only(path) as old:
            tables = _tables(old)
            if "recent_exchange" not in tables:
                self.report.problems.append(f"{path} has no recent_exchange table")
                return
            cleared = dict(old.execute("SELECT scope, cleared_at FROM recent_clear").fetchall()) \
                if "recent_clear" in tables else {}
            forgotten = {(row[0], row[1]) for row in old.execute("SELECT scope, source_id FROM agent_forgotten")} \
                if "agent_forgotten" in tables else set()
            rows = old.execute("SELECT * FROM recent_exchange ORDER BY delivered_at, source_id").fetchall()
        fresh = []
        left_cleared = left_forgotten = 0
        for row in rows:
            key = f"{row['scope']}/{row['source_id']}"
            if (row["scope"], row["source_id"]) in forgotten:
                left_forgotten += 1
            elif row["delivered_at"] <= cleared.get(row["scope"], float("-inf")):
                left_cleared += 1
            elif self.seen("recent_exchange", key):
                self.report.already += 1
            else:
                fresh.append((key, row))
        if left_cleared:
            self.report.skipped.append(f"{left_cleared} exchanges from conversations you cleared in the old bot")
        if left_forgotten:
            self.report.skipped.append(f"{left_forgotten} exchanges you asked the old bot to forget")
        if not fresh:
            return
        newest = self.db.one("SELECT MAX(at) AS at FROM messages")["at"]
        if newest and clock.parse(newest) > _when(fresh[0][1]["delivered_at"]):
            self.report.problems.append(
                "this database already has newer messages, so the old conversation would land out of order; "
                "conversation not imported (run migrate on a fresh data folder)")
            return
        for key, row in fresh:
            platform = _platform(row["scope"])
            said = (row["source_user_text"] or row["user_text"] or "").strip()
            replied = (row["reply_text"] or "").strip()
            said_at = _when(row["user_recorded_at"] or row["delivered_at"])
            if not self.dry_run:
                if said:
                    self._message("user", said, platform, said_at)
                    self._queue_words(said, platform, said_at)
                if replied:
                    self._message("assistant", replied, platform, _when(row["delivered_at"]))
            self.report.messages += bool(said) + bool(replied)
            self.report.owner_words += bool(said)
            self.mark("recent_exchange", key, "messages")

    def _message(self, role: str, text: str, platform: str, at: datetime) -> None:
        self.db.execute("INSERT INTO messages (role, text, platform, at) VALUES (?, ?, ?, ?)",
                        (role, text, platform, clock.iso(at)))

    def _queue_words(self, text: str, platform: str, at: datetime) -> None:
        payload = {"text": text, "platform": platform, "at": clock.iso(at), "imported": True}
        now = clock.iso(clock.utcnow())
        self.db.execute("INSERT INTO memory_queue (kind, payload, next_try_at, created_at) VALUES ('owner_words', ?, ?, ?)",
                        (json.dumps(payload, ensure_ascii=False), now, now))

    # ---- scheduled work ---------------------------------------------------------
    def work(self, path: Path) -> None:
        with _read_only(path) as old:
            if "work" not in _tables(old):
                self.report.problems.append(f"{path} has no work table")
                return
            rows = old.execute("SELECT * FROM work WHERE status IN ('active', 'paused') ORDER BY next_at, id").fetchall()
        now = clock.utcnow()
        past, paused = [], 0
        for row in rows:
            if self.seen("work", row["id"]):
                self.report.already += 1
                continue
            if row["status"] == "paused":
                paused += 1
                continue
            kind = row["kind"] if "kind" in row.keys() else "research"
            due = _when(row["next_at"])
            goal = " ".join(str(row["goal"]).split())
            if kind in REMINDER_KINDS:
                if due <= now:
                    past.append(goal)
                    continue
                new_kind, interval = "reminder", None
            else:
                interval = int(row["interval_seconds"] or 0)
                new_kind, interval = "research", (interval if interval >= 60 else None)
            if not self.dry_run:
                origin = row["origin"] if "origin" in row.keys() else "owner"
                cursor = self.db.execute(
                    "INSERT INTO tasks (kind, text, next_run_at, interval_seconds, created_by, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (new_kind, goal, clock.iso(max(due, now)), interval,
                     "angela" if origin == "self" else "owner", clock.iso(now), clock.iso(now)))
                self.mark("work", row["id"], f"tasks/{cursor.lastrowid}")
            self.report.tasks += 1
        if paused:
            self.report.skipped.append(f"{paused} paused scheduled tasks")
        if past:
            self.report.skipped.append(f"{len(past)} reminders whose time had passed: " + "; ".join(
                text[:60] for text in past[:5]) + (" ..." if len(past) > 5 else ""))


def migrate(config: Config, old_home: Path, *, dry_run: bool = False) -> Report:
    report = Report()
    old_home = old_home.expanduser().resolve()
    history = _find(old_home, HISTORY_FILES)
    work = _find(old_home, WORK_FILES)
    report.sources = [str(path) for path in (history, work) if path]
    if not report.sources:
        report.problems.append(f"no old databases under {old_home} (looked for {', '.join(HISTORY_FILES + WORK_FILES)})")
        return report
    db = Database(config.data_dir / "angela.sqlite")
    try:
        if not dry_run:
            report.backup = backup(db, config)
        importer = Importer(db, report, dry_run=dry_run)
        db.execute("BEGIN IMMEDIATE")
        try:
            if history:
                importer.history(history)
            if work:
                importer.work(work)
        except BaseException:
            db.execute("ROLLBACK")
            raise
        db.execute("ROLLBACK" if dry_run else "COMMIT")
        if not dry_run:
            _verify(db, report)
    finally:
        db.close()
    report.skipped.append("the old memory stores and Angela's private notes (memory is rebuilt from your words)")
    return report


def _verify(db: Database, report: Report) -> None:
    rows = db.all("SELECT source, COUNT(*) AS n FROM imported GROUP BY source")
    counted = {row["source"]: row["n"] for row in rows}
    exchanges = counted.get("recent_exchange", 0)
    if exchanges * 2 < report.messages:
        report.problems.append(f"only {exchanges} exchanges are recorded as imported for {report.messages} messages")
    queued = db.one("SELECT COUNT(*) AS n FROM memory_queue WHERE payload LIKE '%\"imported\": true%'")["n"]
    if queued < report.owner_words:
        report.problems.append(f"{queued} owner messages are queued for memory, expected at least {report.owner_words}")
