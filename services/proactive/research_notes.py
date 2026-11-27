"""Task-scoped research observations, change detection and explicit, typed user feedback."""
from contextlib import contextmanager
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import time

from services.orchestrator.context_builder import PREFERENCES
from .event_watcher import describe_changes, transition
from .suggestion_engine import suggest

_SCHEMA = """
CREATE TABLE IF NOT EXISTS observations (
 id TEXT PRIMARY KEY, owner TEXT NOT NULL, task TEXT NOT NULL, execution TEXT NOT NULL,
 source TEXT NOT NULL, tool TEXT NOT NULL, step TEXT NOT NULL, digest TEXT NOT NULL, result TEXT NOT NULL,
 change TEXT NOT NULL, notify INTEGER NOT NULL, created REAL NOT NULL, memory_id TEXT,
 UNIQUE(owner,task,execution));
CREATE INDEX IF NOT EXISTS note_sources ON observations(owner,task,source,tool,created);
CREATE TABLE IF NOT EXISTS feedback (
 id INTEGER PRIMARY KEY, owner TEXT NOT NULL, task TEXT NOT NULL, value TEXT NOT NULL, created REAL NOT NULL,
 future INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS task_birth (
 owner TEXT NOT NULL, task TEXT NOT NULL, born REAL NOT NULL, PRIMARY KEY(owner,task));
"""


class ResearchNotes:
    def __init__(self, path: Path, *, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        self.path.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
        with self._db() as db:
            db.executescript(_SCHEMA)
            if "future" not in {r["name"] for r in db.execute("PRAGMA table_info(feedback)")}:
                db.execute("ALTER TABLE feedback ADD COLUMN future INTEGER NOT NULL DEFAULT 0")
            if "step" not in {r["name"] for r in db.execute("PRAGMA table_info(observations)")}:
                db.execute("ALTER TABLE observations ADD COLUMN step TEXT NOT NULL DEFAULT ''")

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def record(self, owner: str, task_id: str, execution_id: str, result: dict, *, notify_interval=0) -> dict:
        """One receipt per execution; changed observations are the visible research notes."""
        if type(result.get("verified")) is not bool or not isinstance(result.get("digest"), str):
            raise ValueError("Expected a verified receipt or a verifier failure")
        source, tool, digest = result["source"], result["tool"], result["digest"]
        note_id = sha256(json.dumps([owner, task_id, execution_id]).encode()).hexdigest()
        now = self.clock()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT * FROM observations WHERE id=?", (note_id,)).fetchone()
            if previous:
                if previous["digest"] != digest or previous["source"] != source or previous["tool"] != tool:
                    raise ValueError("Execution already owns another observation")
                return self._disposition(previous)
            step = result.get("step_id", "")
            latest = db.execute("""SELECT digest,result FROM observations WHERE owner=? AND task=? AND source=? AND tool=?
                AND step=? AND change!='failed' ORDER BY rowid DESC LIMIT 1""", (owner, task_id, source, tool, step)).fetchone()
            change = transition(latest["digest"] if latest else None, digest) if result["verified"] else "failed"
            last = db.execute("SELECT max(created) FROM observations WHERE owner=? AND task=? AND notify=1",
                              (owner, task_id)).fetchone()[0]
            changes_only = "changes_only" in self._preferences(db, owner, task_id)
            notify = change != "unchanged" and (last is None or now - last >= notify_interval)
            if changes_only and change == "baseline":
                notify = False
            note = dict(result, transition=change, changed=change != "unchanged",
                        suggestion=suggest(result["finding"], change))
            if result.get("goal_met") is False and result["verified"]:
                note["summary"] += " 本次觀測尚未符合指定的完成條件。"
                if change != "unchanged":
                    note["suggestion"] = "下次喚醒時再次核對同一來源與完成條件。"
            if change == "changed" and "sample_lines" in result:
                prior = json.loads(latest["result"])
                delta = describe_changes(prior.get("sample_lines", []), result["sample_lines"])
                note["difference"] = delta
                if delta["added_count"] or delta["removed_count"]:
                    note["summary"] += f" 比對區段新增 {delta['added_count']} 行，移除 {delta['removed_count']} 行。"
            db.execute("""INSERT INTO observations(id,owner,task,execution,source,tool,step,digest,result,change,notify,created)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (note_id, owner, task_id, execution_id, source, tool, step, digest, json.dumps(note), change, notify, now))
            row = db.execute("SELECT * FROM observations WHERE id=?", (note_id,)).fetchone()
            return self._disposition(row)

    @staticmethod
    def _disposition(row) -> dict:
        return {"note_id": row["id"], "changed": row["change"] != "unchanged", "notify": bool(row["notify"]),
                "transition": row["change"], "suggestion": json.loads(row["result"])["suggestion"]}

    def by_execution(self, owner: str, task_id: str, execution_id: str) -> dict | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM observations WHERE owner=? AND task=? AND execution=?",
                             (owner, task_id, execution_id)).fetchone()
            if row:
                return dict(json.loads(row["result"]), **self._disposition(row))
        return None

    def receipts_after(self, owner: str, sequence: int) -> list[dict]:
        """Opaque references for projecting verifier-owned results into local desktop state."""
        with self._db() as db:
            rows = db.execute("""SELECT rowid AS seq,task,execution,digest FROM observations
                                 WHERE owner=? AND rowid>? ORDER BY rowid LIMIT 16""", (owner, sequence))
            return [dict(row) for row in rows]

    def list(self, owner: str, task_id: str, limit: int = 20) -> list[dict]:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Note count must be between 1 and 100")
        with self._db() as db:
            rows = db.execute("""SELECT * FROM observations WHERE owner=? AND task=? AND change!='unchanged'
                ORDER BY rowid DESC LIMIT ?""", (owner, task_id, limit))
            return [dict(json.loads(row["result"]), note_id=row["id"], execution_id=row["execution"],
                         memory_id=row["memory_id"]) for row in rows]

    def register_task(self, owner: str, task_id: str, created_at: float):
        """Use the durable task creation time, even if its first run is days later."""
        with self._db() as db:
            db.execute("INSERT OR IGNORE INTO task_birth VALUES(?,?,?)", (owner, task_id, created_at))

    def feedback(self, owner: str, task_id: str, preference: str, *, future: bool = False):
        if type(future) is not bool or preference not in PREFERENCES:
            raise ValueError("Unknown work preference")
        with self._db() as db:
            db.execute("INSERT INTO feedback(owner,task,value,created,future) VALUES(?,?,?,?,?)",
                       (owner, task_id, preference, self.clock(), future))

    def preferences(self, owner: str, task_id: str) -> tuple[str, ...]:
        with self._db() as db:
            return self._preferences(db, owner, task_id)

    @staticmethod
    def _preferences(db, owner, task_id):
        rows = db.execute("""SELECT value FROM feedback WHERE owner=? AND
            (task=? OR (future=1 AND created<(SELECT born FROM task_birth WHERE owner=? AND task=?)))
            GROUP BY value ORDER BY max(id) DESC""", (owner, task_id, owner, task_id))
        values = [row[0] for row in rows]
        style = next((v for v in values if v in {"brief", "detailed"}), None)
        return tuple(v for v in values if v not in {"brief", "detailed"} or v == style)

    def remember(self, owner: str, task_id: str, note_id: str) -> str:
        """Export only observed operational facts, never the document text or an analysis proposal."""
        from services.core.plugin_manager import task_experience

        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM observations WHERE id=? AND owner=? AND task=?",
                             (note_id, owner, task_id)).fetchone()
            if not row:
                raise ValueError("Unknown research note")
            if row["memory_id"]:
                return row["memory_id"]
            note = json.loads(row["result"])
            if not note["verified"] or note.get("goal_met") is False or row["change"] == "unchanged":
                raise ValueError("Only a verified observation that meets its completion condition can be remembered")
            receipt = {k: note[k] for k in ("source", "tool", "digest", "observed_at", "trust")}
            receipt.update(task_id=task_id, note_id=note_id)
            graph = task_experience(self.path.parent / "experience", owner)
            identifier = graph.save(receipt)
            db.execute("UPDATE observations SET memory_id=? WHERE id=?", (identifier, note_id))
            return identifier

    def recall(self, owner: str, task_id: str, note_id: str) -> dict:
        from services.core.plugin_manager import task_experience

        with self._db() as db:
            row = db.execute("SELECT memory_id FROM observations WHERE id=? AND owner=? AND task=?",
                             (note_id, owner, task_id)).fetchone()
            if not row or not row["memory_id"]:
                raise ValueError("Experience does not exist")
        return task_experience(self.path.parent / "experience", owner).recall(task_id, note_id)
