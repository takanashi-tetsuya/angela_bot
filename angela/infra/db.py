"""The single SQLite database and its migrations."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from importlib import resources
from pathlib import Path


class Database:
    """Thin wrapper over one SQLite file. All access happens on the event-loop thread."""

    def __init__(self, path: Path | str) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.migrate()

    def migrate(self) -> None:
        current = self.conn.execute("PRAGMA user_version").fetchone()[0]
        scripts = sorted(
            (entry for entry in resources.files("angela.infra.migrations").iterdir() if entry.name.endswith(".sql")),
            key=lambda entry: entry.name,
        )
        for script in scripts:
            version = int(script.name.split("_", 1)[0])
            if version <= current:
                continue
            sql = script.read_text(encoding="utf-8")
            with self.conn:
                self.conn.executescript(f"BEGIN;\n{sql}\nPRAGMA user_version={version};")

    @contextmanager
    def transaction(self):
        """Group synchronous changes. Never hold a transaction across an await."""
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            yield

    def execute(self, sql: str, params: tuple | dict = ()) -> sqlite3.Cursor:
        return self.conn.execute(sql, params)

    def one(self, sql: str, params: tuple | dict = ()) -> sqlite3.Row | None:
        return self.conn.execute(sql, params).fetchone()

    def all(self, sql: str, params: tuple | dict = ()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, params).fetchall()

    def close(self) -> None:
        self.conn.close()
