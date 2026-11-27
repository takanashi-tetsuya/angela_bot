"""The finite, read-only projection allowed at the first active character cutover."""
from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3

from services.autonomy.behavior import GOALS
from services.autonomy.model import ACTIONS


def legacy_history(path: Path, owner: str, cutoff: float):
    """Yield (stable source ID, kind, text, observed time), drawn only from certified columns."""
    if not path.is_file():
        return
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        goal_columns = {r[1] for r in db.execute("PRAGMA table_info(state)")}
        if {"owner", "goal", "goal_source"} <= goal_columns:
            allowed = ",".join("?" for _ in GOALS)
            previous = db.execute(f"""SELECT goal FROM state WHERE owner=? AND goal_source='local'
                                   AND goal IN ({allowed})""", (owner, *GOALS)).fetchone()
            if previous:
                # The earlier schema has no goal timestamp. Date this record at the time we read it.
                yield "goal-at-cutover", "history.intention", f"Previous local planner intention: {previous[0]}.", cutoff

        action_columns = {r[1] for r in db.execute("PRAGMA table_info(actions)")}
        if not {"owner", "id", "action", "verified", "status", "started", "ended"} <= action_columns:
            return
        allowed = ",".join("?" for _ in ACTIONS)
        receipts = db.execute(f"""SELECT id,action,ended FROM (
                              SELECT id,action,status,verified,started,ended FROM actions
                              WHERE owner=? ORDER BY rowid DESC LIMIT 256)
                              WHERE verified=1 AND status='completed' AND action IN ({allowed})
                              AND typeof(id)='text' AND length(id) BETWEEN 1 AND 100
                              AND typeof(started) IN ('real','integer') AND typeof(ended) IN ('real','integer')
                              AND started>=0 AND ended>=started AND ended<=?
                              ORDER BY ended DESC,id DESC LIMIT 8""", (owner, *ACTIONS, cutoff)).fetchall()
        for execution_id, action, ended in reversed(receipts):
            source = hashlib.sha256(execution_id.encode()).hexdigest()
            yield "renderer-" + source, "history.renderer_completed", f"Earlier renderer-confirmed action: {action}.", ended
