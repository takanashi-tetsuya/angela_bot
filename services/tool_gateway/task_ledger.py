"""Private, crash-durable grants and execution receipts owned by the Gateway."""
from contextlib import closing, contextmanager
from hashlib import sha256
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import stat

_SCHEMA = """
CREATE TABLE IF NOT EXISTS grants (
    task_id TEXT PRIMARY KEY, scope TEXT NOT NULL, expires REAL NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('active','suspended','revoked'))
);
CREATE TABLE IF NOT EXISTS executions (
    execution_id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES grants(task_id),
    name TEXT NOT NULL, arguments TEXT NOT NULL, revision TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL CHECK(state IN ('pending','refresh','started','finished')),
    request_id TEXT NOT NULL, deadline REAL NOT NULL DEFAULT 0, event TEXT
);
CREATE INDEX IF NOT EXISTS executions_by_task ON executions(task_id, state);
CREATE TABLE IF NOT EXISTS history (
    seq INTEGER PRIMARY KEY, task_id TEXT NOT NULL, execution_id TEXT,
    timestamp REAL NOT NULL, action TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS confirmed_roots (
    task_id TEXT NOT NULL,
    root_path TEXT NOT NULL,
    confirmed_at REAL NOT NULL,
    PRIMARY KEY (task_id, root_path)
);
CREATE TABLE IF NOT EXISTS sandbox_executions (
    execution_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    request_json TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending','started','finished')),
    request_id TEXT NOT NULL,
    deadline REAL NOT NULL DEFAULT 0,
    event TEXT
);
CREATE INDEX IF NOT EXISTS sandbox_executions_by_task ON sandbox_executions(task_id, state);
"""


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", value):
        raise ValueError("Invalid task or execution identifier")
    return value


def packed(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _private_file(path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_nlink != 1 or info.st_mode & 0o077):
        os.close(fd)
        raise PermissionError("Insecure Gateway state file")
    return fd


class TaskLedger:
    def __init__(self, directory: Path):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError("Gateway ledger requires a private operator directory")
        self.directory = directory
        self.path = directory / "receipts.sqlite"
        os.close(_private_file(self.path))
        with self.connection() as db:
            db.executescript(_SCHEMA)

    @contextmanager
    def connection(self):
        with closing(sqlite3.connect(self.path, timeout=10, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA synchronous=FULL")
            yield db

    @contextmanager
    def locked(self, task_id):
        # Different tasks can run concurrently. A completed cancellation is ordered
        # after any previously claimed, bounded operation and before any future one.
        name = sha256(identifier(task_id).encode()).hexdigest() + ".lock"
        fd = _private_file(self.directory / name)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            with self.connection() as db:
                yield db
        finally:
            os.close(fd)


@contextmanager
def transaction(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        db.rollback()
        raise
    else:
        db.commit()
