"""Owner-imported research evidence and append-only draft audit history.

This module does not fetch sources or execute anything in them. Its source labels
and hash establish which text was supplied, not whether its claims are true.
Only an authenticated owner/operator may call the import APIs. Model output must
never be used as their arguments.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from uuid import uuid4

MAX_SOURCE_CHARS = 300
MAX_TEXT_BYTES = 16384
MAX_CONTEXT_CHARS = 6000
MAX_ITEMS = 100
KINDS = frozenset({"owner_text", "owner_file", "owner_calendar", "owner_task_receipt"})
SAFE_FILENAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\.(?:txt|md|ics)", re.I)


def create_tables(db):
    """Initialize within the caller's transaction; do not implicitly commit."""
    db.execute("""CREATE TABLE IF NOT EXISTS work_evidence (
        id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES work(id),
        kind TEXT NOT NULL, source TEXT NOT NULL, content TEXT NOT NULL,
        sha256 TEXT NOT NULL, imported_at REAL NOT NULL,
        UNIQUE(task_id, kind, source, sha256))""")
    db.execute("""CREATE INDEX IF NOT EXISTS work_evidence_task
        ON work_evidence(task_id, imported_at, id)""")
    db.execute("""CREATE TABLE IF NOT EXISTS work_drafts (
        task_id TEXT NOT NULL REFERENCES work(id), run INTEGER NOT NULL,
        checkpoint TEXT NOT NULL, disposition TEXT NOT NULL, created_at REAL NOT NULL,
        evidence_ids TEXT NOT NULL DEFAULT '[]', PRIMARY KEY(task_id, run))""")
    columns = {row[1] for row in db.execute("PRAGMA table_info(work_drafts)")}
    if "evidence_ids" not in columns:
        db.execute("ALTER TABLE work_drafts ADD COLUMN evidence_ids TEXT NOT NULL DEFAULT '[]'")


def record_draft(db, work, result, *, at):
    """Append an unverified model draft after a successful task CAS, in the same transaction.

    The caller must roll back both records if this operation fails.
    """
    checkpoint = result.checkpoint if hasattr(result, "checkpoint") else result["checkpoint"]
    disposition = result.disposition if hasattr(result, "disposition") else result["disposition"]
    if (not isinstance(checkpoint, str) or not 1 <= len(checkpoint) <= 4000
            or disposition not in {"continue", "review"} or not math.isfinite(at)):
        raise ValueError("Invalid unverified draft")
    # This records the evidence IDs actually presented to the model, not an
    # assertion that the model correctly interpreted or verified those sources.
    evidence_ids = list(dict.fromkeys(row["id"] for row in work.get("evidence", [])))
    for key in evidence_ids:
        if db.execute("SELECT 1 FROM work_evidence WHERE task_id=? AND id=?",
                      (work["id"], key)).fetchone() is None:
            raise ValueError("Draft evidence does not belong to the task")
    db.execute("""INSERT INTO work_drafts(task_id,run,checkpoint,disposition,created_at,evidence_ids)
                   VALUES(?,?,?,?,?,?)""",
               (work["id"], work["runs"] + 1, checkpoint, disposition, at, json.dumps(evidence_ids)))


class WorkEvidence:
    def __init__(self, path, *, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        # Existing scheduled-work database, never a new foreign path.
        info = self.path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_mode & 0o077:
            raise PermissionError("Evidence needs a private operator-owned work database")
        with self._db() as db:
            create_tables(db)

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _task(db, task_id):
        row = db.execute("SELECT status FROM work WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise ValueError("Unknown scheduled task")
        return row["status"]

    def add(self, task_id, source, content, *, kind="owner_text"):
        """Record exact UTF-8 data; duplicate imports are idempotent."""
        if (kind not in KINDS or not isinstance(source, str) or not source.strip()
                or len(source) > MAX_SOURCE_CHARS or not source.isprintable()
                or not isinstance(content, str) or not content.strip()
                or len(content.encode("utf-8")) > MAX_TEXT_BYTES or "\0" in content):
            raise ValueError("Expected a source label and bounded nonempty UTF-8 evidence")
        now = self.clock()
        if not math.isfinite(now):
            raise ValueError("Invalid import clock")
        source = source.strip()
        digest = sha256(content.encode("utf-8")).hexdigest()
        key = uuid4().hex
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if self._task(db, task_id) == "cancelled":
                raise ValueError("Task is cancelled")
            prior = db.execute("""SELECT id FROM work_evidence
                WHERE task_id=? AND kind=? AND source=? AND sha256=?""",
                (task_id, kind, source, digest)).fetchone()
            if prior:
                return prior["id"]
            # Bound the task-specific store and model context independently.
            if db.execute("SELECT COUNT(*) FROM work_evidence WHERE task_id=?", (task_id,)).fetchone()[0] >= MAX_ITEMS:
                raise ValueError("Too many evidence records on this task")
            db.execute("INSERT INTO work_evidence VALUES(?,?,?,?,?,?,?)",
                (key, task_id, kind, source, content, digest, now))
            # An ongoing inference may have seen the old evidence set. Never commit it
            # over a new owner observation. Do not resume a paused/review task implicitly.
            db.execute("UPDATE work SET revision=revision+1 WHERE id=?", (task_id,))
        return key

    def list(self, task_id):
        with self._db() as db:
            self._task(db, task_id)
            rows = db.execute("""SELECT * FROM work_evidence WHERE task_id=?
                ORDER BY imported_at,rowid""", (task_id,))
            return [dict(row, provenance="owner_supplied", claims_verified=False) for row in rows]

    def context(self, task_id, *, max_chars=MAX_CONTEXT_CHARS):
        """Latest bounded source excerpts, with explicit unverified-data labels.

        Size applies to the actual JSON representation, including labels and escaping.
        This prevents an owner-imported pile of notes from consuming the context window.
        """
        if type(max_chars) is not int or not 256 <= max_chars <= MAX_CONTEXT_CHARS:
            raise ValueError("Invalid evidence context limit")
        output = []
        remaining = max_chars - 2  # delimiters
        for row in reversed(self.list(task_id)):
            record = {k: row[k] for k in ("id", "kind", "source", "sha256", "imported_at",
                                          "provenance", "claims_verified")}
            content = row["content"]
            record.update(content="", truncated=False)
            base = len(json.dumps(record, ensure_ascii=False, separators=(",", ":"))) + bool(output)
            if base >= remaining:
                continue
            # Binary search max excerpt that fits JSON budget (escapes included).
            lo, hi = 0, min(len(content), remaining - base)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                record.update(content=content[:mid], truncated=mid < len(content))
                if len(json.dumps(record, ensure_ascii=False, separators=(",", ":"))) + bool(output) <= remaining:
                    lo = mid
                else:
                    hi = mid - 1
            if not lo:
                continue
            record.update(content=content[:lo], truncated=lo < len(content))
            size = len(json.dumps(record, ensure_ascii=False, separators=(",", ":"))) + bool(output)
            if size > remaining:
                continue
            remaining -= size
            output.append(record)
            if remaining < 256:
                break
        return list(reversed(output))

    def drafts(self, task_id, *, limit=20):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Invalid draft history limit")
        with self._db() as db:
            self._task(db, task_id)
            rows = db.execute("""SELECT * FROM work_drafts WHERE task_id=?
                ORDER BY run DESC LIMIT ?""", (task_id, limit))
            return [dict(row, evidence_ids=json.loads(row["evidence_ids"]),
                         provenance="model_draft", claims_verified=False) for row in rows]

    async def import_task_receipt(self, task_id, source_task_id, *, call=None):
        """Explicit operator import of a previously authorized, successful read observation.

        No new task, network request or grant is created. Source content remains
        untrusted, even though the original read operation was verified.
        """
        if not re.fullmatch(r"[0-9a-f]{32}", source_task_id):
            raise ValueError("Expected an existing task ID")
        if call is None:
            from services.orchestrator.ipc import request
            call = request
        async with asyncio.timeout(5):
            source_task = await call("show", task_id=source_task_id)
        receipt = source_task.get("last_result") if isinstance(source_task, dict) else None
        if (not isinstance(receipt, dict) or receipt.get("verified") is not True
                or receipt.get("tool") not in {"read_file", "fetch_url", "fetch_issue"}
                or receipt.get("trust") != "untrusted_source"
                or not isinstance(receipt.get("source"), str)
                or not isinstance(receipt.get("digest"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", receipt["digest"])
                or not isinstance(receipt.get("observed_at"), str)
                or not isinstance(receipt.get("sample_lines"), list)):
            raise ValueError("No verified read observation is available for this task")
        lines = receipt["sample_lines"]
        if not lines or any(not isinstance(line, str) for line in lines):
            raise ValueError("No original evidence excerpts are available")
        # Preserve only the useful original samples, never approval details,
        # credentials, proposed code, or execution output.
        record = {k: receipt[k] for k in ("source", "digest", "observed_at", "tool")}
        record["source_task"] = source_task_id
        record["source_claims_verified"] = False
        record["read_receipt_verified"] = True
        record["sample_lines"] = [line[:400] for line in lines[:16]]
        content = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        while len(content.encode("utf-8")) > MAX_TEXT_BYTES and record["sample_lines"]:
            record["sample_lines"].pop()
            content = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        return self.add(task_id, "task:" + source_task_id, content, kind="owner_task_receipt")

    def import_local(self, task_id, directory, name):
        """Operator-only import from an explicitly designated local folder.

        A basename, not a path, is accepted. No links, devices, pipes or traversal;
        directory and file are opened by descriptor before any data is read.
        .ics imports are snapshots, not live calendar subscriptions.
        """
        if not isinstance(name, str) or not SAFE_FILENAME.fullmatch(name):
            raise ValueError("Use a simple .txt, .md or .ics basename in the import folder")
        dirfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if os.fstat(dirfd).st_uid != os.getuid():
                raise PermissionError("Import folder must belong to the operator")
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dirfd)
            try:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or info.st_nlink != 1 or info.st_size > MAX_TEXT_BYTES):
                    raise ValueError("Import needs a bounded regular operator-owned file")
                with os.fdopen(fd, "rb", closefd=False) as stream:
                    raw = stream.read(MAX_TEXT_BYTES + 1)
                if len(raw) > MAX_TEXT_BYTES:
                    raise ValueError("Evidence source exceeds the import limit")
            finally:
                os.close(fd)
        finally:
            os.close(dirfd)
        content = raw.decode("utf-8")
        kind = "owner_calendar" if name.lower().endswith(".ics") else "owner_file"
        # Keep the exact imported text for hashing and reproducibility. No parser
        # executes attachment URLs, alarms, recurrence actions, or embedded links.
        if kind == "owner_calendar" and not content.lstrip("\ufeff \t\r\n").startswith("BEGIN:VCALENDAR"):
            raise ValueError("Expected an iCalendar snapshot")
        return self.add(task_id, name, content, kind=kind)


def main():
    from packages.protocol.contracts.paths import application_home
    from .scheduled_work import ScheduledWork

    home = application_home()
    path = home / "data" / "autonomy" / "scheduled-work.sqlite"
    parser = argparse.ArgumentParser(description="Import owner-selected evidence for scheduled text work")
    sub = parser.add_subparsers(dest="action", required=True)
    add = sub.add_parser("add")
    add.add_argument("task_id")
    add.add_argument("source")
    add.add_argument("content")
    imp = sub.add_parser("import")
    imp.add_argument("task_id")
    imp.add_argument("name", help="Basename in data/autonomy/evidence_import")
    task_import = sub.add_parser("import-task")
    task_import.add_argument("task_id")
    task_import.add_argument("source_task_id", help="Existing operator-authorized task ID")
    for name in ("list", "drafts"):
        cmd = sub.add_parser(name)
        cmd.add_argument("task_id")
    args = parser.parse_args()
    ScheduledWork(path)
    evidence = WorkEvidence(path)
    try:
        if args.action == "add":
            print(evidence.add(args.task_id, args.source, args.content))
        elif args.action == "import":
            print(evidence.import_local(args.task_id, home / "data" / "autonomy" / "evidence_import", args.name))
        elif args.action == "import-task":
            print(asyncio.run(evidence.import_task_receipt(args.task_id, args.source_task_id)))
        else:
            rows = evidence.list(args.task_id) if args.action == "list" else evidence.drafts(args.task_id)
            print(json.dumps(rows, ensure_ascii=False, indent=2))
    except (OSError, ValueError, TimeoutError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
