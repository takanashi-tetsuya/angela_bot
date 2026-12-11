"""Locally persisted working context for the verified personal owner.

The live window is kept in RAM and batch-saved. Personal Core can retain an
archive on disk alongside the window. Tool receipts and explicit privacy
deletions are durable immediately. Old outbox rows are not bulk imported.
"""
from __future__ import annotations

from contextlib import contextmanager, closing
import os
import json
from pathlib import Path
import sqlite3
import stat
import time

from services.core.personal_dialogue_turn import NOTE_MUTATIONS


DEFAULT_BATCH_SIZE = 8
DEFAULT_FLUSH_INTERVAL_SECONDS = 300.0
_NOTE_TOOL_NAMES = tuple(capability.value for capability in NOTE_MUTATIONS)


def _note_tool_receipt(content: str) -> str:
    if not any(name in content for name in _NOTE_TOOL_NAMES):
        return content
    try:
        activity = json.loads(content)
    except ValueError:
        return content
    if not isinstance(activity, dict) or activity.get("tool") not in _NOTE_TOOL_NAMES:
        return content
    # The active notes store owns the text. An archived tool call shouldn't
    # bring a deleted note back into the model's context.
    activity.pop("intention", None)
    arguments = activity.get("arguments")
    if isinstance(arguments, dict):
        activity["arguments"] = {key: arguments[key] for key in ("id", "revision", "kind") if key in arguments}
    result = activity.get("result")
    if isinstance(result, dict):
        receipt = {key: result[key] for key in ("status", "reason", "id", "revision", "deleted_revision") if key in result}
        for key in ("note", "current"):
            if isinstance(note := result.get(key), dict):
                receipt[key] = {field: note[field] for field in ("id", "revision", "kind") if field in note}
        activity["result"] = receipt
    return json.dumps(activity, ensure_ascii=False, separators=(",", ":"))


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
        archive: bool = False,
        max_messages: int = 512,
    ):
        self.path = Path(path)
        self.clock = clock
        self.archive = archive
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
                    user_recorded_at REAL,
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
                CREATE TABLE IF NOT EXISTS agent_activity (
                    scope TEXT NOT NULL, source_id TEXT NOT NULL, id TEXT NOT NULL,
                    at REAL NOT NULL, content TEXT NOT NULL, desktop_only INTEGER NOT NULL,
                    PRIMARY KEY(scope, id)
                );
                CREATE INDEX IF NOT EXISTS agent_activity_order ON agent_activity(scope, at, id);
                CREATE INDEX IF NOT EXISTS agent_activity_source ON agent_activity(scope, source_id);
                CREATE INDEX IF NOT EXISTS agent_exchange_order ON recent_exchange(scope, delivered_at, source_id);
                CREATE TABLE IF NOT EXISTS agent_summary (
                    scope TEXT NOT NULL, audience TEXT NOT NULL, prefix TEXT NOT NULL, summary TEXT NOT NULL,
                    PRIMARY KEY(scope, audience)
                );
                CREATE TABLE IF NOT EXISTS agent_forgotten (
                    scope TEXT NOT NULL, source_id TEXT NOT NULL, PRIMARY KEY(scope, source_id)
                );
                CREATE TABLE IF NOT EXISTS agent_storage (id INTEGER PRIMARY KEY CHECK (id=1));
            """)
            # Existing databases have only the exchange acknowledgement time.
            # Serialize the additive migration before opening the RAM snapshot.
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            if "user_recorded_at" not in {row["name"] for row in db.execute("PRAGMA table_info(recent_exchange)")}:
                db.execute("ALTER TABLE recent_exchange ADD COLUMN user_recorded_at REAL")
            if self.archive:
                db.execute("INSERT OR IGNORE INTO agent_storage VALUES (1)")
            self._retain_archive = db.execute("SELECT 1 FROM agent_storage").fetchone() is not None
        self._ram = sqlite3.connect(":memory:")
        self._ram.row_factory = sqlite3.Row
        self._ram.execute("PRAGMA secure_delete=ON")
        # Load a consistent live window without copying the archive into RAM.
        self._validate_path()
        with closing(sqlite3.connect(self.path, timeout=5)) as disk:
            disk.execute("BEGIN")
            for table in ("recent_exchange", "recent_seen", "recent_clear"):
                self._ram.execute(disk.execute("SELECT sql FROM sqlite_master WHERE name=?", (table,)).fetchone()[0])
            self._ram.executemany("INSERT INTO recent_exchange VALUES (?, ?, ?, ?, ?, ?, ?, ?)", disk.execute("""
                SELECT scope,source_id,reply_id,user_text,source_user_text,reply_text,delivered_at,user_recorded_at
                FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY scope ORDER BY delivered_at DESC, source_id DESC) AS rank
                      FROM recent_exchange) WHERE rank <= ?""", (max(1, max_messages // 2),)))
            for table in ("recent_seen", "recent_clear"):
                self._ram.executemany(f"INSERT INTO {table} VALUES (?, ?)", disk.execute(f"SELECT * FROM {table}"))
            self._ram.commit()
        self._pending = set()
        self._archive_pending = {}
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
                row = (self._archive_pending.get((scope, source_id)) if self._retain_archive else
                       self._ram.execute("SELECT * FROM recent_exchange WHERE scope=? AND source_id=?",
                                         (scope, source_id)).fetchone())
                if row is None:
                    continue
                cutoff = disk.execute("SELECT cleared_at FROM recent_clear WHERE scope=?", (scope,)).fetchone()
                if cutoff is not None and row["delivered_at"] <= cutoff[0]:
                    continue
                disk.execute("INSERT INTO recent_exchange VALUES (?, ?, ?, ?, ?, ?, ?, ?)", tuple(row))
            if not self._retain_archive:
                for scope, limit in self._limits.items():
                    self._prune(disk, scope, limit)
        self._pending.clear()
        self._archive_pending.clear()
        self._limits.clear()
        self._last_flush_at = self.clock()
        self.flush_count += 1

    def close(self):
        if not self._closed:
            self.flush()
            self._ram.close()
            self._closed = True

    def append(self, scope, source_id, reply_id, user_text, source_user_text, reply_text,
               *, delivered_at, max_messages, user_recorded_at=None):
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
            row = (scope, source_id, reply_id, user_text, source_user_text, reply_text,
                   delivered_at, user_recorded_at)
            db.execute("INSERT INTO recent_exchange VALUES (?, ?, ?, ?, ?, ?, ?, ?)", row)
            if self._retain_archive:
                self._archive_pending[scope, source_id] = db.execute(
                    "SELECT * FROM recent_exchange WHERE scope=? AND source_id=?", (scope, source_id)).fetchone()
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

    def read_agent_history(self, scope, *, desktop):
        with self._disk() as db:
            exchanges = {r["source_id"]: r for r in db.execute("SELECT * FROM recent_exchange WHERE scope=?", (scope,))}
            activity = list(db.execute("SELECT * FROM agent_activity WHERE scope=? AND desktop_only<=? ORDER BY at,id",
                                       (scope, int(desktop))))
            forgotten = {r[0] for r in db.execute("SELECT source_id FROM agent_forgotten WHERE scope=?", (scope,))}
            clear = db.execute("SELECT cleared_at FROM recent_clear WHERE scope=?", (scope,)).fetchone()
        cutoff = clear[0] if clear else -1.0
        exchanges.update({source_id: row for (key, source_id), row in self._archive_pending.items()
                          if key == scope and source_id not in forgotten and row["delivered_at"] > cutoff})
        receipts = [{**row, "content": _note_tool_receipt(row["content"])} for row in activity]
        return sorted(exchanges.values(), key=lambda row: (row["delivered_at"], row["source_id"])), receipts

    def record_agent_activity(self, scope, source_id, activity_id, *, at, source_at, content, desktop_only):
        with self._disk(write=True) as db:
            db.execute("""INSERT OR IGNORE INTO agent_activity SELECT ?,?,?,?,?,?
                WHERE NOT EXISTS (SELECT 1 FROM agent_forgotten WHERE scope=? AND source_id=?)
                  AND NOT EXISTS (SELECT 1 FROM recent_clear WHERE scope=? AND cleared_at>=?)""",
                (scope, source_id, activity_id, at, _note_tool_receipt(content), int(desktop_only), scope, source_id, scope, source_at))

    def read_agent_summary(self, scope, audience):
        with self._disk() as db:
            row = db.execute("SELECT prefix,summary FROM agent_summary WHERE scope=? AND audience=?", (scope, audience)).fetchone()
        return (tuple(json.loads(row["prefix"])), row["summary"]) if row else None

    def write_agent_summary(self, scope, audience, prefix, summary):
        with self._disk(write=True) as db:
            db.execute("INSERT OR REPLACE INTO agent_summary VALUES (?,?,?,?)", (scope, audience, json.dumps(prefix), summary))

    def clear(self, scope):
        cutoff = self.clock()
        # Explicit deletion is a privacy action: commit its tombstone even if
        # the program subsequently crashes, without saving unrelated turns.
        with self._disk(write=True) as db:
            db.execute("DELETE FROM recent_exchange WHERE scope=?", (scope,))
            db.execute("DELETE FROM agent_activity WHERE scope=?", (scope,))
            db.execute("DELETE FROM agent_summary WHERE scope=?", (scope,))
            db.execute("""INSERT INTO recent_clear VALUES (?, ?)
                ON CONFLICT(scope) DO UPDATE SET cleared_at=max(cleared_at, excluded.cleared_at)""",
                       (scope, cutoff))
        self._archive_pending = {key: row for key, row in self._archive_pending.items() if key[0] != scope}
        with self._db(write=True) as db:
            count = db.execute("DELETE FROM recent_exchange WHERE scope=?", (scope,)).rowcount
            db.execute("""INSERT INTO recent_clear VALUES (?, ?)
                ON CONFLICT(scope) DO UPDATE SET cleared_at=max(cleared_at, excluded.cleared_at)""",
                       (scope, cutoff))
        return count * 2

    def forget(self, scope, source_id):
        self._archive_pending.pop((scope, source_id), None)
        with self._disk(write=True) as db:
            db.execute("INSERT OR IGNORE INTO agent_forgotten VALUES (?,?)", (scope, source_id))
            db.execute("DELETE FROM agent_activity WHERE scope=? AND source_id=?", (scope, source_id))
            db.execute("DELETE FROM agent_summary WHERE scope=?", (scope,))
            db.execute("INSERT OR IGNORE INTO recent_seen VALUES (?, ?)", (scope, source_id))
            db.execute("DELETE FROM recent_exchange WHERE scope=? AND source_id=?", (scope, source_id))
        with self._db(write=True) as db:
            db.execute("INSERT OR IGNORE INTO recent_seen VALUES (?, ?)", (scope, source_id))
            db.execute("DELETE FROM recent_exchange WHERE scope=? AND source_id=?", (scope, source_id))
