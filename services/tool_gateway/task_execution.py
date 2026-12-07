"""Task-scoped Gateway execution with durable pre-dispatch claims and human decisions."""
from dataclasses import replace
from functools import partial
import json
import math
from pathlib import Path
import subprocess
import time
from uuid import uuid4

from .approval_manager import ApprovalRequest
from .audit_log import AuditLog
from .codex_guard import review_outcome
from .command_executor import execute
from .policy_engine import INTERACTIVE_DIAGNOSTICS, LEVELS, load_policy
from .task_ledger import TaskLedger, identifier, packed, transaction
from .workspace import FILE_LIMIT, Workspace, WorkspaceConflict

_NETWORK_READS = {"fetch_issue", "fetch_url"}
_INDETERMINATE = "Execution indeterminate after an interruption; inspect its effects before proposing a new operation"


def _normalize_grants(grants, policy):
    if not isinstance(grants, list) or len(grants) > 64:
        raise ValueError("Expected up to 64 explicit task grants")
    scope = {}
    for grant in grants:
        if not isinstance(grant, dict) or set(grant) not in ({"name", "arguments"}, {"name", "arguments", "standing"}):
            raise ValueError("Invalid grant fields")
        name, arguments = grant["name"], grant["arguments"]
        standing = grant.get("standing", False)
        if isinstance(name, str) and (name in INTERACTIVE_DIAGNOSTICS or name == "reviewed_run_test"):
            raise ValueError("Operation is interactive only")
        if (not isinstance(arguments, dict) or type(standing) is not bool
                or (standing and name not in _NETWORK_READS)):
            raise ValueError("Standing approval is limited to exact public read-only sources")
        validate = arguments
        if name == "write_file" and arguments.keys() == {"path"}:
            validate = {**arguments, "content": ""}
        policy.command(name, validate)
        key = packed([name, arguments])
        if key in scope:
            raise ValueError("Duplicate grant")
        scope[key] = standing
    return packed(scope)


def _result(request_id, name, status, output, exit_code):
    return {"type": "tool.result", "payload": {"request_id": request_id, "name": name, "level": LEVELS[name],
            "status": status, "output": output, "exit_code": exit_code}}


def _preview(request_id, command, deadline):
    argv = list(command.argv)
    if command.name == "write_file":
        argv.append("create" if command.revision == "new" else "replace sha256:" + command.revision)
    return {"type": "tool.approval_requested", "payload": {"request_id": request_id, "name": command.name,
            "level": command.level, "argv": argv, "expires_at": deadline}}


class ScopedGateway:
    def __init__(self, home: Path, *, clock=time.time, reviewer=review_outcome,
                 executor=partial(execute, read_limit=FILE_LIMIT), policy_path=None):
        self.ledger = TaskLedger(home / "data/tool_gateway")
        self.workspace = Workspace(home / "tool_workspace")
        self.audit = AuditLog(home / "logs/tool_gateway.jsonl")
        self.clock = clock
        self.reviewer = reviewer
        self.executor = executor
        self.policy_path = policy_path

    def _log(self, db, task_id, execution_id, action):
        db.execute("INSERT INTO history(task_id, execution_id, timestamp, action) VALUES(?,?,?,?)",
                   (task_id, execution_id, self.clock(), action))

    def register(self, task_id, grants, expires_at):
        if type(expires_at) not in (float, int) or not math.isfinite(expires_at):
            raise ValueError("Task grants require a finite deadline")
        scope = _normalize_grants(grants, load_policy(self.policy_path))
        with self.ledger.locked(task_id) as db, transaction(db):
            previous = db.execute("SELECT * FROM grants WHERE task_id=?", (task_id,)).fetchone()
            if previous and previous["scope"]:
                if (scope, expires_at) != (previous["scope"], previous["expires"]):
                    raise ValueError("Existing task authority cannot be expanded or extended")
                return
            if expires_at <= self.clock():
                raise ValueError("Task grant has expired")
            # A stop can arrive before an initial worker registers. Its fence wins
            # permanently for a revoked task, or until explicit resume for a paused one.
            if previous:
                db.execute("UPDATE grants SET scope=?,expires=? WHERE task_id=?", (scope, expires_at, task_id))
                self._log(db, task_id, None, "scope_recorded_while_stopped")
            else:
                db.execute("INSERT INTO grants VALUES(?,?,?,'active')", (task_id, scope, expires_at))
                self._log(db, task_id, None, "granted")

    def _set_state(self, task_id, state):
        with self.ledger.locked(task_id) as db, transaction(db):
            grant = db.execute("SELECT * FROM grants WHERE task_id=?", (task_id,)).fetchone()
            if grant is None and state in ("suspended", "revoked"):
                db.execute("INSERT INTO grants VALUES(?,'',0,?)", (task_id, state))
                self._log(db, task_id, None, state)
                return
            if grant is None:
                raise ValueError("Unknown task grant")
            if grant["state"] == state:
                return
            if grant["state"] == "revoked" or (state == "active" and self.clock() >= grant["expires"]):
                raise ValueError("Task authority is no longer available")
            db.execute("UPDATE grants SET state=? WHERE task_id=?", (state, task_id))
            if state != "active":
                # Invalidate all previously displayed approval handles. Reissue only
                # after an explicit resume and a fresh revision check and review.
                db.execute("""UPDATE executions SET state='refresh', request_id='', deadline=0, event=NULL
                              WHERE task_id=? AND state='pending'""", (task_id,))
            self._log(db, task_id, None, state)

    def suspend(self, task_id):
        self._set_state(task_id, "suspended")

    def resume(self, task_id):
        self._set_state(task_id, "active")

    def revoke(self, task_id):
        self._set_state(task_id, "revoked")

    @staticmethod
    def _grant(db, task_id):
        grant = db.execute("SELECT * FROM grants WHERE task_id=?", (task_id,)).fetchone()
        if grant is None:
            raise ValueError("Unknown task grant")
        return grant

    def _active(self, db, task_id):
        grant = self._grant(db, task_id)
        if grant["state"] != "active" or self.clock() >= grant["expires"]:
            raise ValueError("Task grant expired, paused or revoked")
        return grant

    def _permission(self, db, task_id, execution_id, name, arguments):
        grant = self._active(db, task_id)
        scopes = json.loads(grant["scope"])
        key = packed([name, arguments])
        if key not in scopes and name == "write_file" and arguments.keys() == {"path", "content"}:
            key = packed([name, {"path": arguments["path"]}])
        if key not in scopes:
            self._log(db, task_id, execution_id, "outside_grant")
            raise ValueError("Operation outside the task grant")
        return scopes[key], grant["expires"]

    @staticmethod
    def _lookup(db, task_id, execution_id):
        row = db.execute("SELECT * FROM executions WHERE execution_id=?", (identifier(execution_id),)).fetchone()
        if row and row["task_id"] != task_id:
            raise ValueError("Execution belongs to another task")
        return row

    def _finish(self, db, task_id, execution_id, event):
        with transaction(db):
            db.execute("UPDATE executions SET state='finished', event=? WHERE execution_id=?",
                       (packed(event), execution_id))
            self._log(db, task_id, execution_id, event["payload"]["status"])
        return event

    def _receipt(self, db, row):
        if row["state"] == "started":
            # The per-task execution lock is ours; the previous process lost it
            # without committing a receipt. Retrying could repeat an external effect.
            event = _result(row["request_id"], row["name"], "error", _INDETERMINATE, None)
            self._log(db, row["task_id"], row["execution_id"], "execution_interrupted")
            return self._finish(db, row["task_id"], row["execution_id"], event)
        if row["state"] == "pending" and self.clock() >= row["deadline"]:
            event = _result(row["request_id"], row["name"], "denied", "Human approval expired", None)
            self._log(db, row["task_id"], row["execution_id"], "approval_expired")
            return self._finish(db, row["task_id"], row["execution_id"], event)
        return json.loads(row["event"]) if row["event"] else None

    def receipt(self, task_id, execution_id):
        with self.ledger.locked(task_id) as db:
            self._active(db, task_id)
            row = self._lookup(db, task_id, execution_id)
            return self._receipt(db, row) if row else None

    def inspect(self, task_id, execution_id):
        with self.ledger.locked(task_id) as db:
            self._grant(db, task_id)
            row = self._lookup(db, task_id, execution_id)
            return self._receipt(db, row) if row else None

    def run(self, task_id, execution_id, name, arguments):
        identifier(execution_id)
        if not isinstance(arguments, dict):
            raise ValueError("Expected a tool argument object")
        policy = load_policy(self.policy_path)
        command = policy.command(name, arguments)
        with self.ledger.locked(task_id) as db:
            standing, expires = self._permission(db, task_id, execution_id, name, arguments)
            existing = self._lookup(db, task_id, execution_id)
            if existing:
                if existing["name"] != name or existing["arguments"] != packed(arguments):
                    raise ValueError("Execution identity already bound to different arguments")
                if existing["state"] != "refresh":
                    return self._receipt(db, existing)
            if name == "write_file":
                command = replace(command, revision=self.workspace.revision(command.argv[1]))
            request = ApprovalRequest(uuid4().hex, command, expires, task_id, execution_id)
            if not existing:
                with transaction(db):
                    db.execute("""INSERT INTO executions(task_id,execution_id,name,arguments,state,request_id)
                                  VALUES(?,?,?,?,'refresh','')""", (task_id, execution_id, name, packed(arguments)))
                    self._log(db, task_id, execution_id, "requested")
            if command.level == "L2":
                try:
                    review = self.reviewer(command)
                except Exception:
                    review = "unavailable"
                self.audit.record("review_" + review, request)
                if review not in {"allowed", "unconfigured"}:
                    self.audit.record("denied", request, output="Automatic review declined", exit_code=None)
                    return self._finish(db, task_id, execution_id,
                                        _result(request.request_id, name, "denied", "Automatic review declined", None))
                self._active(db, task_id)
                if not standing:
                    deadline = min(expires, self.clock() + policy.approval_ttl_seconds)
                    event = _preview(request.request_id, command, deadline)
                    self.audit.record("approval_requested", request)
                    with transaction(db):
                        db.execute("""UPDATE executions SET state='pending',revision=?,request_id=?,deadline=?,event=?
                                      WHERE execution_id=?""", (command.revision, request.request_id, deadline,
                                                               packed(event), execution_id))
                        self._log(db, task_id, execution_id, "approval_requested")
                    return event
            return self._dispatch(db, request, "standing_read" if standing else "auto_allowed")

    def decide(self, task_id, execution_id, request_id, approved):
        if type(approved) is not bool or not isinstance(request_id, str) or not request_id:
            raise ValueError("Expected a human decision on an exact preview")
        with self.ledger.locked(task_id) as db:
            self._active(db, task_id)
            row = self._lookup(db, task_id, execution_id)
            if not row or row["request_id"] != request_id:
                raise ValueError("Unknown, stale or cross-task approval")
            event = self._receipt(db, row)
            if event["type"] == "tool.result":
                return event
            if not approved:
                self._log(db, task_id, execution_id, "user_denied")
                return self._finish(db, task_id, execution_id,
                                    _result(request_id, row["name"], "denied", "Declined by user", None))
            args = json.loads(row["arguments"])
            self._permission(db, task_id, execution_id, row["name"], args)
            try:
                command = load_policy(self.policy_path).command(row["name"], args)
            except ValueError:
                return self._finish(db, task_id, execution_id,
                                    _result(request_id, row["name"], "denied", "Tool policy changed", None))
            request = ApprovalRequest(request_id, replace(command, revision=row["revision"]),
                                      row["deadline"], task_id, execution_id)
            return self._dispatch(db, request, "approved")

    def _dispatch(self, db, request, authorization):
        command = request.command
        task_id, execution_id = request.task_id, request.execution_id
        self.audit.record(authorization, request)
        self._active(db, task_id)
        if self.clock() >= request.expires_at or not load_policy(self.policy_path).permits(command):
            return self._finish(db, task_id, execution_id,
                                _result(request.request_id, command.name, "denied", "Grant or approval expired", None))
        with transaction(db):
            db.execute("UPDATE executions SET state='started',request_id=?,event=NULL WHERE execution_id=?",
                       (request.request_id, execution_id))
            self._log(db, task_id, execution_id, authorization)
        try:
            outcome = self.executor(command, self.workspace)
            status, output, code = ("ok" if outcome.exit_code == 0 else "error"), outcome.output, outcome.exit_code
        except WorkspaceConflict as error:
            status, output, code = "error", str(error), None
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            status, output, code = "error", "Tool unavailable or workspace access denied", None
        event = _result(request.request_id, command.name, status, output, code)
        self.audit.record(status, request, output=output, exit_code=code)
        return self._finish(db, task_id, execution_id, event)
