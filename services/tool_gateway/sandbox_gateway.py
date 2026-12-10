"""Task-scoped Codex-style sandbox execution gateway with approval modes, Guardian review, and durable receipts."""
from __future__ import annotations

from collections.abc import Callable
from hashlib import sha256
import json
from pathlib import Path
import time
from typing import Sequence
from uuid import uuid4

from .approval_policy import (
    ApprovalMode,
    OperatorApprovalSettings,
    PermanentBoundaryViolation,
    SandboxCommandRequest,
    check_permanent_boundaries,
)
from .audit_log import AuditLog
from .codex_guard import ReviewVerdict, review_sandbox_request
from .codex_sandbox import (
    DEFAULT_MAX_OUTPUT_BYTES,
    DEFAULT_TIMEOUT_SECONDS,
    CodexSandboxRunner,
    SandboxConfigurationError,
    SandboxError,
    SandboxResult,
    validate_writable_root,
)
from .managed_proxy import ManagedAllowlistProxy
from .task_ledger import TaskLedger, identifier, packed, transaction

_INDETERMINATE = (
    "Sandbox execution indeterminate after an interruption; "
    "inspect workspace effects and audit logs before proposing a retry"
)

SandboxReviewerFn = Callable[[dict[str, object]], ReviewVerdict]


def _serialize_request(req: SandboxCommandRequest) -> str:
    return packed(
        {
            "argv": list(req.argv),
            "writable_roots": [str(r) for r in req.writable_roots],
            "cwd": str(req.cwd),
            "allowed_domains": list(req.allowed_domains),
            "timeout_seconds": req.timeout_seconds,
            "max_output_bytes": req.max_output_bytes,
        }
    )


def _deserialize_request(raw: str, *, default_writable_root: Path) -> SandboxCommandRequest:
    data = json.loads(raw)
    roots = [Path(p) for p in data["writable_roots"]]
    extra = [r for r in roots if r != default_writable_root]
    return SandboxCommandRequest.build(
        data["argv"],
        default_writable_root=default_writable_root,
        extra_writable_roots=extra,
        cwd=Path(data["cwd"]),
        allowed_domains=data["allowed_domains"],
        timeout_seconds=data["timeout_seconds"],
        max_output_bytes=data["max_output_bytes"],
    )


def _combined_output(stdout: str, stderr: str) -> str:
    if stdout and stderr:
        return stdout.rstrip("\n") + "\n" + stderr.rstrip("\n")
    return (stdout or stderr).rstrip("\n")


class SandboxGateway:
    """Orchestrates hard policy, approval modes, Guardian fail-closed review, durable receipts, and sandbox execution."""

    def __init__(
        self,
        home: Path,
        *,
        runner: CodexSandboxRunner | None = None,
        approval_settings: OperatorApprovalSettings | None = None,
        reviewer: SandboxReviewerFn | None = None,
        clock: Callable[[], float] = time.time,
        approval_ttl_seconds: int = 60,
    ) -> None:
        self.home = Path(home).resolve()
        ws = self.home / "tool_workspace"
        ws.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.default_writable_root = validate_writable_root(ws)
        self.ledger = TaskLedger(self.home / "data/tool_gateway")
        self.audit = AuditLog(self.home / "logs/tool_gateway.jsonl")
        self.runner = runner if runner is not None else CodexSandboxRunner()
        self.approval_settings = (
            approval_settings if approval_settings is not None else OperatorApprovalSettings()
        )
        self._reviewer = reviewer if reviewer is not None else review_sandbox_request
        self.clock = clock
        if type(approval_ttl_seconds) is not int or not 1 <= approval_ttl_seconds <= 3600:
            raise ValueError("approval_ttl_seconds must be an integer between 1 and 3600")
        self.approval_ttl_seconds = approval_ttl_seconds

    @property
    def approval_mode(self) -> ApprovalMode:
        return self.approval_settings.mode

    def set_approval_mode(self, mode: ApprovalMode | str) -> ApprovalMode:
        previous, current = self.approval_settings.set_mode(mode)
        self.audit.record_sandbox(
            "approval_mode_changed",
            previous_mode=previous.value,
            approval_mode=current.value,
        )
        return current

    def confirmed_writable_roots(self, task_id: str) -> tuple[str, ...]:
        identifier(task_id)
        with self.ledger.locked(task_id) as db:
            rows = db.execute(
                "SELECT root_path FROM confirmed_roots WHERE task_id=? ORDER BY root_path",
                (task_id,),
            ).fetchall()
            return tuple(row["root_path"] for row in rows)

    def _log_history(self, db, task_id: str, execution_id: str | None, action: str) -> None:
        db.execute(
            "INSERT INTO history(task_id, execution_id, timestamp, action) VALUES(?,?,?,?)",
            (task_id, execution_id, self.clock(), action),
        )

    @staticmethod
    def _lookup(db, task_id: str, execution_id: str):
        row = db.execute(
            "SELECT * FROM sandbox_executions WHERE execution_id=?",
            (identifier(execution_id),),
        ).fetchone()
        if row is not None and row["task_id"] != task_id:
            raise ValueError("Execution belongs to another task")
        return row

    def _confirmed_set(self, db, task_id: str) -> set[str]:
        rows = db.execute(
            "SELECT root_path FROM confirmed_roots WHERE task_id=?",
            (task_id,),
        ).fetchall()
        confirmed = {str(self.default_writable_root)}
        confirmed.update(row["root_path"] for row in rows)
        return confirmed

    def _record_confirmed_roots(self, db, task_id: str, roots: Sequence[Path]) -> None:
        now = self.clock()
        for root in roots:
            if root == self.default_writable_root:
                continue
            db.execute(
                "INSERT OR IGNORE INTO confirmed_roots(task_id, root_path, confirmed_at) VALUES(?,?,?)",
                (task_id, str(root), now),
            )

    def _make_receipt(
        self,
        *,
        request_id: str,
        status: str,
        output: str,
        exit_code: int | None,
        req: SandboxCommandRequest,
        approval_mode: ApprovalMode,
        review_outcome: str,
        level: str = "L2",
        stdout: str = "",
        stderr: str = "",
        timed_out: bool = False,
        output_truncated: bool = False,
        duration_ms: int = 0,
        proxy_summary: dict[str, object] | None = None,
        denial_reason: str = "",
    ) -> dict[str, object]:
        payload: dict[str, object] = {
            "request_id": request_id,
            "name": "sandbox_exec",
            "level": level,
            "status": status,
            "output": output,
            "stdout": stdout,
            "stderr": stderr,
            "exit_code": exit_code,
            "sandbox": {
                "argv": list(req.argv),
                "writable_roots": [str(r) for r in req.writable_roots],
                "working_dir": str(req.cwd),
                "allowed_domains": list(req.allowed_domains),
                "network_mode": req.network_mode,
                "approval_mode": approval_mode.value,
                "review_outcome": review_outcome,
                "timed_out": timed_out,
                "output_truncated": output_truncated,
                "duration_ms": duration_ms,
                "proxy_summary": proxy_summary,
            },
        }
        if denial_reason:
            payload["denial_reason"] = denial_reason
        return {"type": "tool.result", "payload": payload}

    def _resolve_row(self, db, row) -> dict[str, object] | None:
        if row["state"] == "started":
            data = json.loads(row["request_json"])
            event = {
                "type": "tool.result",
                "payload": {
                    "request_id": row["request_id"],
                    "name": "sandbox_exec",
                    "level": "L2",
                    "status": "error",
                    "output": _INDETERMINATE,
                    "stdout": "",
                    "stderr": "",
                    "exit_code": None,
                    "sandbox": {
                        "argv": data["argv"],
                        "writable_roots": data["writable_roots"],
                        "working_dir": data["cwd"],
                        "allowed_domains": data["allowed_domains"],
                        "network_mode": "managed_proxy" if data["allowed_domains"] else "restricted",
                        "approval_mode": self.approval_mode.value,
                        "review_outcome": "interrupted",
                        "timed_out": False,
                        "output_truncated": False,
                        "duration_ms": 0,
                        "proxy_summary": None,
                    },
                },
            }
            with transaction(db):
                db.execute(
                    "UPDATE sandbox_executions SET state='finished', event=? WHERE execution_id=?",
                    (packed(event), row["execution_id"]),
                )
                self._log_history(db, row["task_id"], row["execution_id"], "execution_interrupted")
            return event

        if row["state"] == "pending" and self.clock() >= row["deadline"]:
            data = json.loads(row["request_json"])
            event = {
                "type": "tool.result",
                "payload": {
                    "request_id": row["request_id"],
                    "name": "sandbox_exec",
                    "level": "L2",
                    "status": "denied",
                    "output": "Human approval expired",
                    "stdout": "",
                    "stderr": "",
                    "exit_code": None,
                    "denial_reason": "approval_expired",
                    "sandbox": {
                        "argv": data["argv"],
                        "writable_roots": data["writable_roots"],
                        "working_dir": data["cwd"],
                        "allowed_domains": data["allowed_domains"],
                        "network_mode": "managed_proxy" if data["allowed_domains"] else "restricted",
                        "approval_mode": self.approval_mode.value,
                        "review_outcome": "expired",
                        "timed_out": False,
                        "output_truncated": False,
                        "duration_ms": 0,
                        "proxy_summary": None,
                    },
                },
            }
            with transaction(db):
                db.execute(
                    "UPDATE sandbox_executions SET state='finished', event=? WHERE execution_id=?",
                    (packed(event), row["execution_id"]),
                )
                self._log_history(db, row["task_id"], row["execution_id"], "approval_expired")
            return event

        return json.loads(row["event"]) if row["event"] else None

    def receipt(self, task_id: str, execution_id: str) -> dict[str, object] | None:
        identifier(task_id)
        identifier(execution_id)
        with self.ledger.locked(task_id) as db:
            row = self._lookup(db, task_id, execution_id)
            return self._resolve_row(db, row) if row is not None else None

    def _run_guardian_fail_closed(self, req: SandboxCommandRequest) -> ReviewVerdict:
        try:
            verdict = self._reviewer(req.guardian_payload())
        except Exception:
            return ReviewVerdict("unavailable", reason="reviewer_exception")
        if not isinstance(verdict, ReviewVerdict):
            return ReviewVerdict("unavailable", reason="invalid_verdict_type")
        return verdict

    def _dispatch(
        self,
        db,
        *,
        task_id: str,
        execution_id: str,
        request_id: str,
        req: SandboxCommandRequest,
        approval_mode: ApprovalMode,
        review_outcome: str,
        dispatch_action: str,
        managed_proxy: ManagedAllowlistProxy | None = None,
    ) -> dict[str, object]:
        with transaction(db):
            db.execute(
                "UPDATE sandbox_executions SET state='started', request_id=?, deadline=0 WHERE execution_id=?",
                (request_id, execution_id),
            )
            self._log_history(db, task_id, execution_id, dispatch_action)

        self.audit.record_sandbox(
            dispatch_action,
            task_id=task_id,
            execution_id=execution_id,
            request_id=request_id,
            approval_mode=approval_mode.value,
            argv=list(req.argv),
            writable_roots=[str(r) for r in req.writable_roots],
            allowed_domains=list(req.allowed_domains),
            network_mode=req.network_mode,
        )

        try:
            result: SandboxResult = self.runner.run(
                req.argv,
                writable_roots=req.writable_roots,
                cwd=req.cwd,
                allowed_domains=req.allowed_domains,
                managed_proxy=managed_proxy,
                timeout_seconds=req.timeout_seconds,
                max_output_bytes=req.max_output_bytes,
            )
        except SandboxConfigurationError as exc:
            event = self._make_receipt(
                request_id=request_id,
                status="denied",
                output=f"Sandbox helper unavailable (fail-closed): {exc}",
                exit_code=None,
                req=req,
                approval_mode=approval_mode,
                review_outcome=review_outcome,
                denial_reason="sandbox_helper_unavailable",
            )
        except SandboxError as exc:
            event = self._make_receipt(
                request_id=request_id,
                status="error",
                output=str(exc),
                exit_code=None,
                req=req,
                approval_mode=approval_mode,
                review_outcome=review_outcome,
            )
        except OSError:
            event = self._make_receipt(
                request_id=request_id,
                status="error",
                output="Sandbox execution failed on host",
                exit_code=None,
                req=req,
                approval_mode=approval_mode,
                review_outcome=review_outcome,
            )
        else:
            combined = _combined_output(result.stdout, result.stderr)
            status = "ok" if result.exit_code == 0 and not result.timed_out and not result.output_truncated else "error"
            event = self._make_receipt(
                request_id=request_id,
                status=status,
                output=combined,
                exit_code=result.exit_code,
                req=req,
                approval_mode=approval_mode,
                review_outcome=review_outcome,
                stdout=result.stdout,
                stderr=result.stderr,
                timed_out=result.timed_out,
                output_truncated=result.output_truncated,
                duration_ms=result.duration_ms,
                proxy_summary=result.proxy_summary,
            )

        payload = event["payload"]
        assert isinstance(payload, dict)
        out_text = str(payload.get("output", ""))
        self.audit.record_sandbox(
            str(payload["status"]),
            task_id=task_id,
            execution_id=execution_id,
            request_id=request_id,
            approval_mode=approval_mode.value,
            review_outcome=review_outcome,
            exit_code=payload.get("exit_code"),
            writable_roots=[str(r) for r in req.writable_roots],
            allowed_domains=list(req.allowed_domains),
            network_mode=req.network_mode,
            proxy_summary=payload["sandbox"].get("proxy_summary"),  # type: ignore[union-attr]
            output_sha256=sha256(out_text.encode("utf-8")).hexdigest() if out_text else "",
        )

        with transaction(db):
            db.execute(
                "UPDATE sandbox_executions SET state='finished', event=? WHERE execution_id=?",
                (packed(event), execution_id),
            )
            self._log_history(db, task_id, execution_id, str(payload["status"]))
        return event

    def propose(
        self,
        task_id: str,
        execution_id: str,
        argv: Sequence[str],
        *,
        extra_writable_roots: Sequence[str | Path] = (),
        cwd: str | Path | None = None,
        allowed_domains: Sequence[str] = (),
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
        managed_proxy: ManagedAllowlistProxy | None = None,
    ) -> dict[str, object]:
        """Evaluate a sandboxed command proposal against hard policy, approval mode, and Guardian."""
        identifier(task_id)
        identifier(execution_id)
        mode = self.approval_mode

        try:
            req = SandboxCommandRequest.build(
                argv,
                default_writable_root=self.default_writable_root,
                extra_writable_roots=extra_writable_roots,
                cwd=cwd,
                allowed_domains=allowed_domains,
                timeout_seconds=timeout_seconds,
                max_output_bytes=max_output_bytes,
            )
        except PermanentBoundaryViolation as exc:
            request_id = uuid4().hex
            self.audit.record_sandbox(
                "permanent_boundary_denied",
                task_id=task_id,
                execution_id=execution_id,
                request_id=request_id,
                approval_mode=mode.value,
                category=exc.category,
                argv=list(argv) if isinstance(argv, (list, tuple)) else [],
            )
            return {
                "type": "tool.result",
                "payload": {
                    "request_id": request_id,
                    "name": "sandbox_exec",
                    "level": "L3",
                    "status": "denied",
                    "output": str(exc),
                    "stdout": "",
                    "stderr": "",
                    "exit_code": None,
                    "denial_reason": exc.category,
                },
            }

        req_json = _serialize_request(req)

        with self.ledger.locked(task_id) as db:
            existing = self._lookup(db, task_id, execution_id)
            if existing is not None:
                if existing["request_json"] != req_json:
                    raise ValueError("Execution identity already bound to different arguments")
                return self._resolve_row(db, existing)  # type: ignore[return-value]

            request_id = uuid4().hex
            confirmed = self._confirmed_set(db, task_id)
            new_roots = tuple(r for r in req.writable_roots if str(r) not in confirmed)

            with transaction(db):
                db.execute(
                    """INSERT INTO sandbox_executions(execution_id, task_id, request_json, state, request_id, deadline, event)
                       VALUES(?,?,?,'pending',?,0,NULL)""",
                    (execution_id, task_id, req_json, request_id),
                )
                self._log_history(db, task_id, execution_id, "requested")

            # First-time extra writable root ALWAYS requires one human confirmation in every mode.
            if new_roots or mode == ApprovalMode.MANUAL:
                deadline = self.clock() + self.approval_ttl_seconds
                reason = (
                    "new_writable_root_confirmation"
                    if new_roots
                    else "manual_approval_required"
                )
                preview = req.preview_event(
                    request_id,
                    approval_mode=mode,
                    new_writable_roots=new_roots,
                    expires_at=deadline,
                    reason=reason,
                )
                self.audit.record_sandbox(
                    "approval_requested",
                    task_id=task_id,
                    execution_id=execution_id,
                    request_id=request_id,
                    approval_mode=mode.value,
                    reason=reason,
                    argv=list(req.argv),
                    writable_roots=[str(r) for r in req.writable_roots],
                    new_writable_roots=[str(r) for r in new_roots],
                    allowed_domains=list(req.allowed_domains),
                    network_mode=req.network_mode,
                )
                with transaction(db):
                    db.execute(
                        "UPDATE sandbox_executions SET state='pending', request_id=?, deadline=?, event=? WHERE execution_id=?",
                        (request_id, deadline, packed(preview), execution_id),
                    )
                    self._log_history(db, task_id, execution_id, "approval_requested")
                return preview

            if mode == ApprovalMode.AUTO_REVIEW:
                verdict = self._run_guardian_fail_closed(req)
                self.audit.record_sandbox(
                    "review_" + verdict.outcome,
                    task_id=task_id,
                    execution_id=execution_id,
                    request_id=request_id,
                    approval_mode=mode.value,
                    risk_level=verdict.risk_level,
                    reason=verdict.reason,
                    argv=list(req.argv),
                    writable_roots=[str(r) for r in req.writable_roots],
                    allowed_domains=list(req.allowed_domains),
                )
                if not verdict.fail_closed_allowed:
                    denial = self._make_receipt(
                        request_id=request_id,
                        status="denied",
                        output=f"Guardian review declined or unavailable ({verdict.outcome})",
                        exit_code=None,
                        req=req,
                        approval_mode=mode,
                        review_outcome=verdict.outcome,
                        denial_reason=f"guardian_{verdict.outcome}",
                    )
                    with transaction(db):
                        db.execute(
                            "UPDATE sandbox_executions SET state='finished', event=? WHERE execution_id=?",
                            (packed(denial), execution_id),
                        )
                        self._log_history(db, task_id, execution_id, "review_denied")
                    return denial

                return self._dispatch(
                    db,
                    task_id=task_id,
                    execution_id=execution_id,
                    request_id=request_id,
                    req=req,
                    approval_mode=mode,
                    review_outcome=verdict.outcome,
                    dispatch_action="auto_review_allowed",
                    managed_proxy=managed_proxy,
                )

            # ApprovalMode.FULL_ACCESS (permanent boundaries + confirmed roots + sandbox isolation still active).
            return self._dispatch(
                db,
                task_id=task_id,
                execution_id=execution_id,
                request_id=request_id,
                req=req,
                approval_mode=mode,
                review_outcome="skipped_full_access",
                dispatch_action="full_access_allowed",
                managed_proxy=managed_proxy,
            )

    def decide(
        self,
        task_id: str,
        execution_id: str,
        request_id: str,
        approved: bool,
        *,
        managed_proxy: ManagedAllowlistProxy | None = None,
    ) -> dict[str, object]:
        """Apply a human approval decision bound to an exact pending preview."""
        identifier(task_id)
        identifier(execution_id)
        if type(approved) is not bool or not isinstance(request_id, str) or not request_id:
            raise ValueError("Expected a boolean human decision bound to an exact request_id")

        with self.ledger.locked(task_id) as db:
            row = self._lookup(db, task_id, execution_id)
            if row is None or row["request_id"] != request_id:
                raise ValueError("Unknown, stale, or cross-task approval request")

            resolved = self._resolve_row(db, row)
            assert resolved is not None
            if resolved["type"] == "tool.result":
                return resolved

            mode = self.approval_mode
            req = _deserialize_request(
                row["request_json"],
                default_writable_root=self.default_writable_root,
            )

            if not approved:
                denial = self._make_receipt(
                    request_id=request_id,
                    status="denied",
                    output="Declined by user",
                    exit_code=None,
                    req=req,
                    approval_mode=mode,
                    review_outcome="user_denied",
                    denial_reason="user_denied",
                )
                self.audit.record_sandbox(
                    "denied",
                    task_id=task_id,
                    execution_id=execution_id,
                    request_id=request_id,
                    approval_mode=mode.value,
                    reason="user_denied",
                    argv=list(req.argv),
                )
                with transaction(db):
                    db.execute(
                        "UPDATE sandbox_executions SET state='finished', event=? WHERE execution_id=?",
                        (packed(denial), execution_id),
                    )
                    self._log_history(db, task_id, execution_id, "user_denied")
                return denial

            # Re-verify permanent boundaries on approval.
            check_permanent_boundaries(req.argv)

            # Confirm any newly declared extra writable roots for reuse within this task.
            with transaction(db):
                self._record_confirmed_roots(db, task_id, req.writable_roots)
                self._log_history(db, task_id, execution_id, "approved")

            return self._dispatch(
                db,
                task_id=task_id,
                execution_id=execution_id,
                request_id=request_id,
                req=req,
                approval_mode=mode,
                review_outcome="human_approved",
                dispatch_action="approved",
                managed_proxy=managed_proxy,
            )
