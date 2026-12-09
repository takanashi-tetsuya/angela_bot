"""Bounded, locally persisted working context for the verified personal owner.

Confirmed exchanges are projected into RAM and batch-saved on orderly shutdown.
Explicit privacy deletions persist immediately; no ordinary turn touches disk.
Source identifiers (without content) prevent retry from resurrecting cleared,
forgotten, or evicted exchanges. Old outbox rows are not bulk imported.
"""
from __future__ import annotations

from contextlib import contextmanager, closing
import os
from pathlib import Path
import sqlite3
import stat
import time


DEFAULT_BATCH_SIZE = 8
DEFAULT_FLUSH_INTERVAL_SECONDS = 300.0


def _env_batch_size() -> int:
    raw = os.getenv("ANGELA_RECENT_CONTEXT_BATCH_SIZE", "").strip()
    if not raw:
        return DEFAULT_BATCH_SIZE
    val = int(raw)
    if val < 0:
        raise ValueError("ANGELA_RECENT_CONTEXT_BATCH_SIZE must be >= 0")
    return val


def _env_flush_interval() -> float:
    raw = os.getenv("ANGELA_RECENT_CONTEXT_FLUSH_SECONDS", "").strip()
    if not raw:
        return DEFAULT_FLUSH_INTERVAL_SECONDS
    val = float(raw)
    if val < 0:
        raise ValueError("ANGELA_RECENT_CONTEXT_FLUSH_SECONDS must be >= 0")
    return val


class RecentContextStore:
    def __init__(
        self,
        path: Path,
        *,
        clock=time.time,
        batch_size: int | None = None,
        flush_interval_seconds: float | None = None,
    ):
        self.path = Path(path)
        self.clock = clock
        self.batch_size = _env_batch_size() if batch_size is None else int(batch_size)
        self.flush_interval_seconds = (
            _env_flush_interval() if flush_interval_seconds is None else float(flush_interval_seconds)
        )
        if self.batch_size < 0 or self.flush_interval_seconds < 0:
            raise ValueError("Recent context batch_size and flush_interval_seconds must be >= 0")
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._validate_path(create=True)
        with self._disk(write=True) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS recent_exchange (
                    scope TEXT NOT NULL,
                    source_id TEXT NOT NULL,
                    reply_id TEXT NOT NULL,
                    user_text TEXT NOT NULL,
                    source_user_text TEXT,
                    reply_text TEXT NOT NULL,
                    delivered_at REAL NOT NULL,
                    PRIMARY KEY(scope, source_id)
                );
                CREATE TABLE IF NOT EXISTS recent_seen (
                    scope TEXT NOT NULL,
                    source_id TEXT NOT NULL,
                    PRIMARY KEY(scope, source_id)
                );
                CREATE TABLE IF NOT EXISTS recent_clear (
                    scope TEXT PRIMARY KEY,
                    cleared_at REAL NOT NULL
                );
            """)
        self._ram = sqlite3.connect(":memory:")
        self._ram.row_factory = sqlite3.Row
        self._ram.execute("PRAGMA secure_delete=ON")
        # Read the prior snapshot once, outside a transaction.
        self._validate_path()
        with closing(sqlite3.connect(self.path, timeout=5)) as disk:
            disk.backup(self._ram)
        self._pending = set()
        self._limits = {}
        self._last_flush_at = self.clock()
        self.flush_count = 0
        self._closed = False

    def _validate_path(self, *, create=False):
        # SQLite uses paths for its rollback journal. Require an operator-owned,
        # non-writable-by-others parent, plus a private regular DB (no aliases).
        directory = os.open(self.path.parent, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
        try:
            parent = os.fstat(directory)
            if parent.st_uid != os.getuid() or parent.st_mode & 0o022:
                raise PermissionError("Recent context directory must be owned and writable only by its owner")
            flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
            if create:
                flags |= os.O_CREAT
            fd = os.open(self.path.name, flags, 0o600, dir_fd=directory)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                    raise PermissionError("Recent context requires an owner-only regular database file")
                os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
        finally:
            os.close(directory)

    @contextmanager
    def _disk(self, *, write=False):
        self._validate_path()
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA secure_delete=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        finally:
            db.close()

    @contextmanager
    def _db(self, *, write=False):
        if self._closed:
            raise RuntimeError("Recent context is closed")
        with self._ram:
            yield self._ram

    @staticmethod
    def _prune(db, scope, max_messages):
        db.execute("""DELETE FROM recent_exchange WHERE scope=? AND source_id IN (
            SELECT source_id FROM recent_exchange WHERE scope=?
            ORDER BY delivered_at DESC, source_id DESC LIMIT -1 OFFSET ?)""",
                   (scope, scope, max(1, max_messages // 2)))

    def flush(self):
        """Merge only this process's new IDs and bounded live rows in one commit."""
        if self._closed or not self._pending:
            return
        with self._disk(write=True) as disk:
            for scope, source_id in self._pending:
                seen = disk.execute("INSERT OR IGNORE INTO recent_seen VALUES (?, ?)", (scope, source_id))
                if seen.rowcount != 1:
                    continue
                row = self._ram.execute("SELECT * FROM recent_exchange WHERE scope=? AND source_id=?",
                                        (scope, source_id)).fetchone()
                if row is None:
                    continue
                cutoff = disk.execute("SELECT cleared_at FROM recent_clear WHERE scope=?", (scope,)).fetchone()
                if cutoff is not None and row["delivered_at"] <= cutoff[0]:
                    continue
                disk.execute("INSERT INTO recent_exchange VALUES (?, ?, ?, ?, ?, ?, ?)", tuple(row))
            for scope, limit in self._limits.items():
                self._prune(disk, scope, limit)
        self._pending.clear()
        self._limits.clear()
        self._last_flush_at = self.clock()
        self.flush_count += 1

    def close(self):
        if not self._closed:
            self.flush()
            self._ram.close()
            self._closed = True

    def append(self, scope, source_id, reply_id, user_text, source_user_text, reply_text,
               *, delivered_at, max_messages):
        with self._db(write=True) as db:
            seen = db.execute("INSERT OR IGNORE INTO recent_seen VALUES (?, ?)",
                              (scope, source_id))
            if seen.rowcount != 1:
                return
            self._pending.add((scope, source_id))
            self._limits[scope] = max_messages
            cutoff = db.execute("SELECT cleared_at FROM recent_clear WHERE scope=?",
                                (scope,)).fetchone()
            if cutoff is not None and delivered_at <= cutoff[0]:
                return
            db.execute("INSERT INTO recent_exchange VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (scope, source_id, reply_id, user_text, source_user_text, reply_text,
                        delivered_at))
            # Keep complete exchanges, never an orphaned reply. Seen IDs contain
            # no message content, and survive eviction to make retries idempotent.
            self._prune(db, scope, max_messages)
        should_flush_count = self.batch_size > 0 and len(self._pending) >= self.batch_size
        should_flush_time = (
            self.flush_interval_seconds > 0
            and (self.clock() - self._last_flush_at) >= self.flush_interval_seconds
        )
        if should_flush_count or should_flush_time:
            self.flush()

    def read(self, scope, max_messages):
        with self._db() as db:
            cutoff = db.execute("SELECT cleared_at FROM recent_clear WHERE scope=?",
                                (scope,)).fetchone()
            rows = db.execute("""SELECT * FROM recent_exchange WHERE scope=?
                ORDER BY delivered_at DESC, source_id DESC LIMIT ?""",
                              (scope, max(1, max_messages // 2))).fetchall()
        return list(reversed(rows)), cutoff[0] if cutoff else -1.0

    def clear(self, scope):
        cutoff = self.clock()
        # Explicit deletion is a privacy action: commit its tombstone even if
        # the program subsequently crashes, without saving unrelated turns.
        with self._disk(write=True) as db:
            db.execute("DELETE FROM recent_exchange WHERE scope=?", (scope,))
            db.execute("""INSERT INTO recent_clear VALUES (?, ?)
                ON CONFLICT(scope) DO UPDATE SET cleared_at=max(cleared_at, excluded.cleared_at)""",
                       (scope, cutoff))
        with self._db(write=True) as db:
            count = db.execute("DELETE FROM recent_exchange WHERE scope=?", (scope,)).rowcount
            db.execute("""INSERT INTO recent_clear VALUES (?, ?)
                ON CONFLICT(scope) DO UPDATE SET cleared_at=max(cleared_at, excluded.cleared_at)""",
                       (scope, cutoff))
        return count * 2

    def forget(self, scope, source_id):
        for transaction in (self._disk, self._db):
            with transaction(write=True) as db:
                db.execute("INSERT OR IGNORE INTO recent_seen VALUES (?, ?)", (scope, source_id))
                db.execute("DELETE FROM recent_exchange WHERE scope=? AND source_id=?",
                           (scope, source_id))
