"""Durable task state and step leases. Every state transition and its journal entry commit together."""
from contextlib import contextmanager
import json
import os
import re
from pathlib import Path
import sqlite3
import stat
import time
from uuid import uuid4

from services.tool_gateway.policy_engine import load_policy

from .task_presentation import completion_message
from .task_schema import SCHEMA
from .task_spec import Claim, encode, number, text, validate_condition, validate_steps

TERMINAL = frozenset({"completed", "failed", "cancelled"})
ROLE_EVENT = {"research": "agent.researching", "monitoring": "agent.researching", "coding": "agent.working"}


class TaskManager:
    def __init__(self, path: Path, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = self.path.parent.lstat()
        if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid() or directory.st_mode & 0o022:
            raise PermissionError("Keep task state in an operator-owned directory")
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_mode & 0o077:
                raise PermissionError("The task database must be a private, single-link regular file")
        finally:
            os.close(fd)
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
        with self._tx() as db:
            existing = {r["name"] for r in db.execute("PRAGMA table_info(tasks)")}
            if "condition" not in existing:
                db.execute("ALTER TABLE tasks ADD COLUMN condition TEXT")
            if "remember_result" not in existing:
                db.execute("ALTER TABLE tasks ADD COLUMN remember_result INTEGER NOT NULL DEFAULT 0")

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path, isolation_level=None, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA synchronous=FULL")
            yield db
        finally:
            db.close()

    @contextmanager
    def _tx(self, *, read=False):
        with self._connect() as db:
            db.execute("BEGIN" if read else "BEGIN IMMEDIATE")
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    @staticmethod
    def _owned(db, owner, task_id):
        row = db.execute("SELECT * FROM tasks WHERE id=? AND owner=?", (task_id, owner)).fetchone()
        if row is None:
            raise ValueError("Unknown task")
        return row

    def _log(self, db, task_id, kind, message, *, notify=True, detail=None):
        db.execute("""INSERT INTO journal(task_id,type,state,message,detail,created_at,notify)
                      SELECT id,?,state,?,?,?,? FROM tasks WHERE id=?""",
                   (kind, message, encode(detail or {}), self.clock(), bool(notify), task_id))

    def _state(self, db, task_id, state, kind, message, *, detail=None, notify=True):
        db.execute("UPDATE tasks SET state=?,updated_at=? WHERE id=?", (state, self.clock(), task_id))
        if state in TERMINAL or state == "paused":
            action = "suspend" if state == "paused" else "revoke"
            self._queue_fence(db, task_id, action)
        self._log(db, task_id, kind, message, notify=notify, detail=detail)

    def _queue_fence(self, db, task_id, action):
        db.execute("""INSERT INTO fences VALUES(?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET
                      action=excluded.action,version=excluded.version,created_at=excluded.created_at""",
                   (task_id, action, uuid4().hex, self.clock()))

    @staticmethod
    def _submission(db, owner, request_id, fingerprint):
        if request_id is None and fingerprint is None:
            return None
        text(request_id, "submission ID", 128)
        if not request_id.isprintable() or not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
            raise ValueError("Expected a printable submission ID and a SHA-256 request fingerprint")
        row = db.execute("SELECT task_id,fingerprint FROM submissions WHERE owner=? AND request_id=?",
                         (owner, request_id)).fetchone()
        if row is None:
            return None
        if row["fingerprint"] != fingerprint:
            raise ValueError("This submission ID belongs to a different request")
        return row["task_id"]

    def find_submission(self, owner, request_id, fingerprint):
        """Look up a committed submission before consulting mutable execution policy."""
        with self._tx(read=True) as db:
            return self._submission(db, owner, request_id, fingerprint)

    def create(self, owner, goal, steps, *, priority=0, interval_seconds=None, event_key=None,
               next_wake=None, expires_at=None, max_runs=1, max_tokens=4096, deadline_seconds=120,
               dependencies=(), notification_interval=0, max_attempts=None, scope=None, use_model=False,
               condition=None, remember_result=False, request_id=None, request_fingerprint=None):
        text(owner, "owner", 256)
        with self._tx() as db:
            prior = self._submission(db, owner, request_id, request_fingerprint)
            if prior is not None:
                return prior
            now = self.clock()
            text(goal, "goal", 4096)
            if type(use_model) is not bool:
                raise ValueError("Expected explicit model opt-in")
            if type(remember_result) is not bool:
                raise ValueError("Expected explicit task memory opt-in")
            plan, grants = validate_steps(steps, scope)
            if condition is not None:
                if len(plan) != 1:
                    raise ValueError("Goal conditions require one read-only source")
                condition = validate_condition(condition, plan[0]["tool"])
            number(priority, "priority", -100, 100, integer=True)
            number(max_runs, "maximum runs", 1, 10000, integer=True)
            number(max_tokens, "token budget", 0, 10_000_000, integer=True)
            number(deadline_seconds, "time budget", 1, 86400 * 30)
            number(notification_interval, "notification interval", 0, 86400 * 365)
            if max_attempts is None:
                max_attempts = len(plan) * max_runs * 3
            number(max_attempts, "attempt budget", 1, 1_000_000, integer=True)
            if interval_seconds is not None:
                number(interval_seconds, "research interval", 1, 366 * 86400)
            if event_key is not None:
                text(event_key, "wake event", 200)
            if max_runs > 1 and interval_seconds is None and event_key is None:
                raise ValueError("Recurring tasks require a time or event trigger")
            if expires_at is None:
                expires_at = now + 30 * 86400
            number(expires_at, "task expiry", now + 0.001, now + 366 * 86400)
            if next_wake is not None:
                number(next_wake, "wake time", 0, expires_at)
            if not isinstance(dependencies, (list, tuple)) or len(dependencies) > 32:
                raise ValueError("Invalid task dependencies")
            dependencies = list(dict.fromkeys(text(dep, "prerequisite", 64) for dep in dependencies))
            task_id = uuid4().hex
            if event_key and event_key.startswith("change:"):
                source = self._owned(db, owner, event_key.removeprefix("change:"))
                if not db.execute("SELECT 1 FROM steps WHERE task_id=? AND role='monitoring'", (source["id"],)).fetchone():
                    raise ValueError("A source-change trigger requires a monitoring task")
            for dep in dependencies:
                self._owned(db, owner, dep)
            wake_at = next_wake if next_wake is not None else (None if event_key else now)
            db.execute("""INSERT INTO tasks(id,owner,goal,state,priority,scope,max_runs,
                          interval_seconds,event_key,next_wake,expires_at,deadline_seconds,max_tokens,
                          max_attempts,notification_interval,created_at,updated_at,use_model,condition,remember_result)
                          VALUES(?,?,?,'created',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (task_id, owner, goal, priority, encode(grants), max_runs, interval_seconds,
                        event_key, wake_at, expires_at, deadline_seconds, max_tokens, max_attempts,
                        notification_interval, now, now, use_model, encode(condition) if condition is not None else None,
                        remember_result))
            if request_id is not None:
                db.execute("INSERT INTO submissions VALUES(?,?,?,?)", (owner, request_id, request_fingerprint, task_id))
            self._log(db, task_id, "agent.idle", "任務已建立。", notify=False)
            self._state(db, task_id, "planning", "agent.planning", "任務計畫與授權已保存。")
            for index, row in enumerate(plan):
                db.execute("INSERT INTO steps VALUES(?,?,?,?,?,?,?,?,?)", (
                    task_id, row["id"], index, row["role"], row["goal"], row["criteria"],
                    row["tool"], encode(row["arguments"]), encode(row["depends_on"])))
            db.executemany("INSERT INTO task_dependencies VALUES(?,?)", ((task_id, dep) for dep in dependencies))
            state = "waiting" if dependencies or wake_at is None else ("sleeping" if wake_at > now else "resumed")
            self._state(db, task_id, state, "agent.idle", "已排入喚醒佇列。", notify=False)
        return task_id

    @staticmethod
    def _steps(db, task):
        rows = db.execute("""SELECT s.*,e.id AS execution_id,e.status,e.preview,e.result,e.approved
                             FROM steps s LEFT JOIN executions e
                               ON e.task_id=s.task_id AND e.step_id=s.id AND e.run=?
                             WHERE s.task_id=? ORDER BY s.ordinal""", (task["run"], task["id"]))
        result = []
        for row in rows:
            item = dict(row)
            for key in ("arguments", "depends_on", "preview", "result"):
                if item[key] is not None:
                    item[key] = json.loads(item[key])
            item["status"] = item["status"] or "pending"
            result.append(item)
        return result

    def get(self, owner, task_id):
        with self._tx(read=True) as db:
            row = self._owned(db, owner, task_id)
            task = dict(row)
            task["use_model"] = bool(task["use_model"])
            task["remember_result"] = bool(task["remember_result"])
            task["condition"] = json.loads(task["condition"]) if task["condition"] else None
            task["scope"] = json.loads(task["scope"])
            task["last_result"] = json.loads(task["last_result"]) if task["last_result"] else None
            task["steps"] = self._steps(db, row)
            task["dependencies"] = [r[0] for r in db.execute(
                "SELECT prerequisite FROM task_dependencies WHERE task_id=? ORDER BY prerequisite", (task_id,))]
            task["progress"] = {"finished": sum(s["status"] == "succeeded" for s in task["steps"]), "total": len(task["steps"])}
            return task

    def list(self, owner, limit=100, *, after=None):
        """Newest first. The last task ID is a stable cursor even when other tasks change state."""
        number(limit, "list limit", 1, 500, integer=True)
        with self._tx(read=True) as db:
            constraint, params = "", [owner]
            if after:
                cursor = db.execute("SELECT created_at,rowid FROM tasks WHERE owner=? AND id=?", (owner, after)).fetchone()
                if not cursor:
                    raise ValueError("Unknown task list cursor")
                constraint = "AND (created_at,rowid)<(?,?)"
                params.extend(cursor)
            rows = db.execute(f"""SELECT id,goal,state,priority,run,max_runs,next_wake,updated_at,error
                                  FROM tasks WHERE owner=? {constraint}
                                  ORDER BY created_at DESC,rowid DESC LIMIT ?""", (*params, limit))
            return [dict(row) for row in rows]

    def events(self, owner, after=0, limit=100):
        number(after, "event cursor", 0, 2**63 - 1, integer=True)
        number(limit, "event limit", 1, 500, integer=True)
        with self._tx(read=True) as db:
            rows = db.execute("""SELECT j.* FROM journal j JOIN tasks t ON t.id=j.task_id
                                 WHERE t.owner=? AND j.id>? ORDER BY j.id LIMIT ?""", (owner, after, limit))
            return [dict(id=r["id"], task_id=r["task_id"], type=r["type"], state=r["state"], created_at=r["created_at"],
                         notify=bool(r["notify"]), payload={"task_id": r["task_id"], "message": r["message"], **json.loads(r["detail"])})
                    for r in rows]

    def pending_approvals(self, owner, *, after="", limit=100):
        """Page current previews by task ID; historical or expired handles are never redisplayed."""
        number(limit, "pending approval limit", 1, 500, integer=True)
        with self._tx(read=True) as db:
            now = self.clock()
            rows = db.execute("""SELECT t.id AS task_id,e.id AS execution_id,e.preview
                                 FROM tasks t JOIN executions e ON e.task_id=t.id AND e.run=t.run
                                 WHERE t.owner=? AND t.id>? AND t.state='awaiting_approval' AND t.expires_at>?
                                 AND e.status='awaiting_approval' AND e.deadline_at>? ORDER BY t.id LIMIT ?""",
                              (owner, after, now, now, limit))
            return [dict(task_id=r["task_id"], execution_id=r["execution_id"], preview=json.loads(r["preview"])) for r in rows]

    def pending_fences(self, owner, limit=32):
        """Bound the work per scheduler turn; newest stop intents supersede stale ones."""
        number(limit, "pending fence limit", 1, 500, integer=True)
        with self._tx(read=True) as db:
            rows = db.execute("""SELECT f.task_id,f.action,f.version FROM fences f JOIN tasks t ON t.id=f.task_id
                                 WHERE t.owner=? ORDER BY f.created_at,f.rowid LIMIT ?""", (owner, limit))
            return [dict(row) for row in rows]

    def acknowledge_fence(self, task_id, version):
        """An acknowledgement of a previous suspend cannot erase a subsequent revocation."""
        with self._tx() as db:
            applied = db.execute("DELETE FROM fences WHERE task_id=? AND version=?", (task_id, version))
            return bool(applied.rowcount)

    def pending_memories(self, owner, limit=4):
        """Read a batch of completed task experiences awaiting long-term storage."""
        number(limit, "pending memory limit", 1, 100, integer=True)
        with self._tx(read=True) as db:
            rows = db.execute("""SELECT m.task_id,m.note_id FROM memory_outbox m JOIN tasks t ON t.id=m.task_id
                                 WHERE t.owner=? ORDER BY m.rowid LIMIT ?""", (owner, limit))
            return [dict(row) for row in rows]

    def acknowledge_memory(self, owner, task_id, note_id):
        with self._tx() as db:
            self._owned(db, owner, task_id)
            applied = db.execute("DELETE FROM memory_outbox WHERE task_id=? AND note_id=?", (task_id, note_id))
            return bool(applied.rowcount)

    def _fail_task(self, db, task_id, reason):
        db.execute("UPDATE tasks SET error=? WHERE id=?", (reason, task_id))
        db.execute("""UPDATE executions SET status='failed',lease=NULL,ended_at=? WHERE task_id=?
                      AND status IN ('running','deciding','awaiting_approval','retry')""", (self.clock(), task_id))
        self._state(db, task_id, "failed", "agent.task_failed", reason)

    def _issue(self, db, task, step, execution, *, approved=None, preview=None, new=False):
        now = self.clock()
        deadline = min(task["expires_at"], now + task["deadline_seconds"] - task["seconds_used"])
        if deadline <= now or task["attempts"] >= task["max_attempts"]:
            self._fail_task(db, task["id"], "任務的執行期限或嘗試次數已用盡。")
            return None
        lease = uuid4().hex
        status = "deciding" if approved is not None else "running"
        if new:
            db.execute("""INSERT INTO executions(id,task_id,step_id,run,status,lease,started_at,deadline_at)
                          VALUES(?,?,?,?,?,?,?,?)""", (execution, task["id"], step["id"], task["run"], status, lease, now, deadline))
        else:
            db.execute("""UPDATE executions SET status=?,lease=?,started_at=?,deadline_at=?,approved=? WHERE id=?""",
                       (status, lease, now, deadline, approved, execution))
        db.execute("UPDATE tasks SET attempts=attempts+1 WHERE id=?", (task["id"],))
        self._state(db, task["id"], "running", ROLE_EVENT[step["role"]], "工作項目執行中。", detail={"execution_id": execution})
        return Claim(task["id"], task["owner"], step["id"], execution, step["role"], step["tool"], step["arguments"],
                     step["goal"], step["criteria"], task["run"], task["expires_at"], deadline,
                     task["max_tokens"] - task["tokens_used"], lease, preview, approved)

    def claim(self):
        """Commit a fresh lease and intent before returning a capability to the dispatcher."""
        now = self.clock()
        with self._tx() as db:
            for expired in db.execute("""SELECT id FROM tasks WHERE expires_at<=?
                                         AND state NOT IN ('completed','failed','cancelled')""", (now,)).fetchall():
                self._fail_task(db, expired[0], "任務授權已到期。")
            late = db.execute("""SELECT t.id,e.status FROM tasks t JOIN executions e ON e.task_id=t.id
                                 WHERE t.state IN ('running','awaiting_approval') AND e.deadline_at<=?
                                 AND e.status IN ('running','deciding','awaiting_approval')""", (now,)).fetchall()
            for row in late:
                reason = "人工批准已到期。" if row["status"] == "awaiting_approval" else "工作項目已超過執行時限。"
                self._fail_task(db, row["id"], reason)
            candidates = db.execute("""SELECT * FROM tasks t WHERE state IN ('resumed','running','waiting','sleeping','created')
                                       AND next_wake<=?
                                       AND NOT EXISTS(SELECT 1 FROM executions e WHERE e.task_id=t.id AND e.run=t.run
                                                      AND e.status IN ('running','deciding','awaiting_approval'))
                                       ORDER BY priority DESC,next_wake,created_at,rowid""", (now,))
            for task in candidates:
                deps = [r[0] for r in db.execute("""SELECT p.state FROM task_dependencies d JOIN tasks p
                                                    ON p.id=d.prerequisite WHERE d.task_id=?""", (task["id"],))]
                if any(s in ("cancelled", "failed") for s in deps):
                    self._fail_task(db, task["id"], "前置任務已失敗或被撤銷。")
                    continue
                if any(s != "completed" for s in deps):
                    continue
                steps = self._steps(db, task)
                done = {s["id"] for s in steps if s["status"] == "succeeded"}
                for step in steps:
                    if step["status"] not in {"pending", "retry"} or not done.issuperset(step["depends_on"]):
                        continue
                    pending = step["execution_id"] is None
                    execution = uuid4().hex if pending else step["execution_id"]
                    approved = None if step["approved"] is None else bool(step["approved"])
                    claim = self._issue(db, task, step, execution, approved=approved, preview=step["preview"], new=pending)
                    if claim is not None:
                        return claim
                    break
        return None

    def previous_result(self, claim):
        with self._tx(read=True) as db:
            self._owned(db, claim.owner, claim.task_id)
            row = db.execute("""SELECT result FROM executions WHERE task_id=? AND step_id=?
                                AND run<? AND status='succeeded' ORDER BY run DESC LIMIT 1""",
                             (claim.task_id, claim.step_id, claim.run)).fetchone()
            return json.loads(row[0]) if row else None

    @staticmethod
    def _leased(db, claim):
        return db.execute("""SELECT e.* FROM executions e JOIN tasks t ON t.id=e.task_id
                             WHERE e.id=? AND e.task_id=? AND e.step_id=? AND e.run=? AND e.lease=? AND t.owner=?
                             AND e.status IN ('running','deciding')""",
                          (claim.execution_id, claim.task_id, claim.step_id, claim.run, claim.lease, claim.owner)).fetchone()

    def is_active(self, claim):
        with self._tx(read=True) as db:
            task = self._owned(db, claim.owner, claim.task_id)
            lease = self._leased(db, claim)
            return bool(task["state"] == "running" and lease and self.clock() < min(lease["deadline_at"], task["expires_at"]))

    def _charge(self, db, execution, now):
        elapsed = max(0, min(now, execution["deadline_at"]) - execution["started_at"])
        db.execute("UPDATE tasks SET seconds_used=seconds_used+? WHERE id=?", (elapsed, execution["task_id"]))

    def reserve_tokens(self, claim, amount):
        """Persist a conservative inference charge before dispatch, including if the host crashes."""
        number(amount, "token reservation", 1, 10_000_000, integer=True)
        with self._tx() as db:
            task = self._owned(db, claim.owner, claim.task_id)
            row = self._leased(db, claim)
            if (not row or row["token_reservation"] or not task["use_model"] or task["state"] != "running"
                    or self.clock() >= row["deadline_at"] or task["tokens_used"] + amount > task["max_tokens"]):
                return False
            db.execute("UPDATE executions SET token_reservation=? WHERE id=?", (amount, row["id"]))
            db.execute("UPDATE tasks SET tokens_used=tokens_used+? WHERE id=?", (amount, claim.task_id))
            return True

    def await_approval(self, claim, preview):
        data = preview.get("payload", preview) if isinstance(preview, dict) else {}
        request_id = text(data.get("request_id"), "gateway request ID", 128)
        if data.get("name") != claim.tool or data.get("level") != "L2" or not isinstance(data.get("argv"), list):
            raise ValueError("Approval preview does not match the delegated operation")
        policy = load_policy()
        expected = list(policy.command(claim.tool, claim.arguments).argv)
        if claim.tool == "write_file":
            revision = data["argv"][-1] if data["argv"] else None
            if not isinstance(revision, str) or (revision != "create" and not revision.startswith("replace sha256:")):
                raise ValueError("Expected the reviewed workspace revision")
            expected.append(revision)
        if data["argv"] != expected:
            raise ValueError("Approval arguments differ from the delegated action")
        if len(encode(data).encode()) > 60_000:
            raise ValueError("Approval preview too large")
        now = self.clock()
        with self._tx() as db:
            task = self._owned(db, claim.owner, claim.task_id)
            row = self._leased(db, claim)
            if not row or task["state"] != "running" or now >= row["deadline_at"]:
                return False
            self._charge(db, row, now)
            limit = min(now + policy.approval_ttl_seconds, task["expires_at"])
            expiry = min(limit, number(data.get("expires_at", limit), "approval expiry", 0, 1e12))
            if expiry <= now:
                self._fail_task(db, task["id"], "人工批准已到期。")
                return False
            db.execute("""UPDATE executions SET status='awaiting_approval',lease=NULL,preview=?,approved=NULL,
                          deadline_at=? WHERE id=?""", (encode(data), expiry, claim.execution_id))
            self._state(db, task["id"], "awaiting_approval", "agent.awaiting_approval", "工作項目需要您的批准。",
                        detail={"execution_id": claim.execution_id, "request_id": request_id, "preview": data})
            return True

    def approval(self, owner, task_id, execution_id, approved, *, request_id):
        if type(approved) is not bool:
            raise ValueError("Expected a boolean decision")
        with self._tx() as db:
            task = self._owned(db, owner, task_id)
            if task["state"] != "awaiting_approval" or task["expires_at"] <= self.clock():
                raise ValueError("Task has no active approval")
            step = next((s for s in self._steps(db, task) if s["execution_id"] == execution_id and s["status"] == "awaiting_approval"), None)
            if step is None or step["preview"]["request_id"] != request_id:
                raise ValueError("Stale or foreign approval")
            until = db.execute("SELECT deadline_at FROM executions WHERE id=?", (execution_id,)).fetchone()[0]
            if until <= self.clock():
                raise ValueError("Approval has expired")
            self._log(db, task_id, "agent.working", "使用者已決定此次批准。", notify=False,
                      detail={"execution_id": execution_id, "request_id": request_id, "approved": approved})
            result = self._issue(db, task, step, execution_id, approved=approved, preview=step["preview"])
        if result is None:
            raise ValueError("Task budget exhausted")
        return result

    def finish(self, claim, result, *, tokens=0, verified=True):
        if not verified or (isinstance(result, dict) and result.get("verified", True) is not True):
            return self.fail(claim, "工作結果未通過驗證。")
        number(tokens, "token cost", 0, 10_000_000, integer=True)
        if not isinstance(result, dict) or len(encode(result).encode()) > 65536:
            raise ValueError("A bounded structured result is required")
        now = self.clock()
        with self._tx() as db:
            task = self._owned(db, claim.owner, claim.task_id)
            row = self._leased(db, claim)
            if not row or task["state"] != "running":
                return False
            self._charge(db, row, now)
            if now > row["deadline_at"] or task["tokens_used"] + tokens > task["max_tokens"]:
                db.execute("UPDATE executions SET status='failed',ended_at=?,lease=NULL WHERE id=?", (now, row["id"]))
                self._fail_task(db, claim.task_id, "工作項目超出時間或 Token 預算。")
                return False
            serialized = encode(result)
            db.execute("""UPDATE executions SET status='succeeded',ended_at=?,result=?,lease=NULL
                          WHERE id=?""", (now, serialized, row["id"]))
            db.execute("UPDATE tasks SET tokens_used=tokens_used+?,last_result=?,updated_at=? WHERE id=?",
                       (tokens, serialized, now, task["id"]))
            self._log(db, task["id"], "agent.working", "工作結果已驗證並建立檢查點。",
                      detail={"execution_id": claim.execution_id}, notify=False)
            steps = self._steps(db, task)
            step = next(s for s in steps if s["execution_id"] == claim.execution_id)
            if step["role"] == "monitoring" and result.get("verified") is True and result.get("transition") == "changed":
                self._wake(db, task["owner"], "change:" + task["id"], claim.execution_id)
            if not all(s["status"] == "succeeded" for s in steps):
                return True
            changed = any(s["result"].get("changed", True) and s["result"].get("notify", True) for s in steps)
            notify = changed and (task["last_notified"] is None or now - task["last_notified"] >= task["notification_interval"])
            again = task["run"] < task["max_runs"]
            if task["condition"]:
                if result.get("goal_met") is True:
                    again = False
                elif not again:
                    self._fail_task(db, task["id"], "已用盡檢查次數，最後一次可核對的觀測仍未滿足目標條件。")
                    return True
            message = completion_message(steps, again)
            if not again:
                self._state(db, task["id"], "completed", "agent.task_completed", message[:700], notify=notify)
                if task["remember_result"]:
                    for step in steps:
                        receipt = step["result"]
                        note_id = receipt.get("note_id")
                        if (receipt.get("verified") is True and receipt.get("goal_met") is not False
                                and receipt.get("transition") != "unchanged" and isinstance(note_id, str) and note_id):
                            db.execute("INSERT OR IGNORE INTO memory_outbox VALUES(?,?)", (task["id"], note_id))
            else:
                wake = now + task["interval_seconds"] if task["interval_seconds"] else None
                if task["pending_event"]:
                    wake = now
                db.execute("UPDATE tasks SET run=run+1,next_wake=?,pending_event=0 WHERE id=?", (wake, task["id"]))
                self._state(db, task["id"], "sleeping" if wake is not None else "waiting",
                            "agent.task_completed", message[:700], notify=notify)
            if notify:
                db.execute("UPDATE tasks SET last_notified=? WHERE id=?", (now, task["id"]))
            return True

    def fail(self, claim, reason):
        reason = text(reason, "failure reason", 4096)
        with self._tx() as db:
            task = self._owned(db, claim.owner, claim.task_id)
            row = self._leased(db, claim)
            if not row or task["state"] != "running":
                return False
            now = self.clock()
            self._charge(db, row, now)
            db.execute("UPDATE executions SET status='failed',lease=NULL,ended_at=?,result=? WHERE id=?",
                       (now, encode({"error": reason}), claim.execution_id))
            self._fail_task(db, task["id"], reason)
            return True

    def pause(self, owner, task_id):
        return self._stop(owner, task_id, cancel=False)

    def cancel(self, owner, task_id):
        return self._stop(owner, task_id, cancel=True)

    def _stop(self, owner, task_id, *, cancel):
        with self._tx() as db:
            task = self._owned(db, owner, task_id)
            if task["state"] == ("cancelled" if cancel else "paused"):
                return False
            if task["state"] in TERMINAL:
                raise ValueError("Task is already terminal")
            now = self.clock()
            live = db.execute("SELECT * FROM executions WHERE task_id=? AND status IN ('running','deciding')", (task_id,)).fetchall()
            for execution in live:
                self._charge(db, execution, now)
            status = "revoked" if cancel else "retry"
            # The permanent execution ID survives suspension. Gateway receipts settle effects that raced it.
            db.execute("""UPDATE executions SET status=?,lease=NULL,preview=NULL,approved=NULL
                          WHERE task_id=? AND status IN ('running','deciding','retry','awaiting_approval')""",
                       (status, task_id))
            db.execute("UPDATE tasks SET previous_state=state WHERE id=?", (task_id,))
            self._state(db, task_id, "cancelled" if cancel else "paused", "agent.idle",
                        "任務已撤銷。" if cancel else "任務已暫停。")
            return True

    def prepare_resume(self, owner, task_id):
        """Re-arm the suspension fence before the Gateway temporarily reopens the scope."""
        with self._tx() as db:
            task = self._owned(db, owner, task_id)
            if task["state"] != "paused" or task["expires_at"] <= self.clock():
                raise ValueError("Only a paused, unexpired task can resume")
            self._queue_fence(db, task_id, "suspend")

    def resume(self, owner, task_id):
        with self._tx() as db:
            task = self._owned(db, owner, task_id)
            if task["state"] != "paused" or task["expires_at"] <= self.clock():
                raise ValueError("Only a paused, unexpired task can resume")
            state = task["previous_state"] if task["previous_state"] in {"waiting", "sleeping"} else "resumed"
            db.execute("DELETE FROM fences WHERE task_id=? AND action='suspend'", (task_id,))
            self._state(db, task_id, state, "agent.idle", "任務已恢復。")
            return True

    def wake(self, owner, event_key, event_id):
        text(event_key, "wake key", 200)
        text(event_id, "event ID", 256)
        if event_key.startswith("change:"):
            raise ValueError("Source-change events are emitted by verified monitoring results")
        with self._tx() as db:
            return self._wake(db, owner, event_key, event_id)

    def _wake(self, db, owner, event_key, event_id):
        now = self.clock()
        count = 0
        rows = db.execute("""SELECT id,state FROM tasks WHERE owner=? AND event_key=? AND expires_at>?
                             AND state NOT IN ('completed','failed','cancelled','paused')""", (owner, event_key, now)).fetchall()
        for task in rows:
            inserted = db.execute("INSERT OR IGNORE INTO wakes VALUES(?,?)", (task["id"], event_id))
            if not inserted.rowcount:
                continue
            if task["state"] in {"waiting", "sleeping", "resumed", "created"}:
                db.execute("UPDATE tasks SET next_wake=? WHERE id=?", (now, task["id"]))
                self._state(db, task["id"], "resumed", "agent.idle", "事件已喚醒任務。", notify=False,
                            detail={"event_key": event_key, "event_id": event_id})
            else:
                # Coalesce source changes while a previous check is still running or awaiting consent.
                db.execute("UPDATE tasks SET pending_event=1 WHERE id=?", (task["id"],))
                self._log(db, task["id"], "agent.idle", "已保存下次檢查的喚醒事件。", notify=False,
                          detail={"event_key": event_key, "event_id": event_id})
            count += 1
        return count

    def recover(self):
        """Called under the daemon's exclusive process lock, before dispatch starts."""
        with self._tx() as db:
            interrupted = db.execute("""SELECT e.* FROM executions e JOIN tasks t ON t.id=e.task_id
                                         WHERE t.state='running' AND e.status IN ('running','deciding')""").fetchall()
            for row in interrupted:
                self._charge(db, row, self.clock())
                db.execute("UPDATE executions SET status='retry',lease=NULL WHERE id=?", (row["id"],))
                self._state(db, row["task_id"], "resumed", "agent.idle", "服務已重啟，將核對既有執行紀錄。",
                            detail={"execution_id": row["id"]}, notify=False)
            return len(interrupted)
