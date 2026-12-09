"""An independent, session-scoped tool service over inherited standard I/O."""
from dataclasses import replace
import json
import os
import subprocess
import sys
from time import monotonic
from uuid import uuid4

from packages.protocol.contracts.paths import application_home

from .approval_manager import ApprovalManager, ApprovalRequest
from .approval_policy import ApprovalMode, OperatorApprovalSettings
from .audit_log import AuditLog
from .command_executor import execute
from .policy_engine import INTERACTIVE_DIAGNOSTICS, MANUAL_ONLY, load_policy
from .workspace import Workspace, WorkspaceConflict

MAX_FRAME = 64 * 1024


class GatewaySession:
    def __init__(self, *, policy_path=None, audit_path=None, workspace=None, clock=monotonic, reviewer=None,
                 approval_settings: OperatorApprovalSettings | None = None):
        self._policy_path = policy_path
        self._approvals = ApprovalManager(clock)
        self._audit = AuditLog(audit_path or application_home() / "logs/tool_gateway.jsonl")
        self._workspace = Workspace(workspace or application_home() / "tool_workspace")
        self._reviewer = reviewer
        self._approval_settings = approval_settings or OperatorApprovalSettings()
        self._closed = False

    @property
    def approval_mode(self) -> ApprovalMode:
        return self._approval_settings.mode

    def set_approval_mode(self, mode: ApprovalMode | str) -> ApprovalMode:
        previous, current = self._approval_settings.set_mode(mode)
        self._audit.record_sandbox(
            "approval_mode_changed",
            previous_mode=previous.value,
            approval_mode=current.value,
        )
        return current

    def request(self, name: str, arguments: dict | None = None) -> dict:
        if self._closed:
            raise ValueError("Tool session is closed")
        if type(name) is str and name in MANUAL_ONLY:
            request_id = uuid4().hex
            self._audit.manual_denial(request_id, name)
            return {"type": "tool.result", "payload": {"request_id": request_id, "name": name, "level": "L3",
                    "status": "denied", "output": "Manual workflow required for this operation", "exit_code": None}}
        if isinstance(name, str) and name in INTERACTIVE_DIAGNOSTICS and os.getenv("ANGELA_HOST_DIAGNOSTICS") != "1":
            self._audit.record("request_rejected")
            raise ValueError("Interactive host diagnostics are disabled")
        policy = load_policy(self._policy_path)
        try:
            command = policy.command(name, arguments)
            if name == "write_file":
                command = replace(command, revision=self._workspace.revision(command.argv[1]))
            if name == "reviewed_run_test" and self._workspace.revision(command.argv[3]) != command.revision:
                raise ValueError("Registered test does not match operator digest")
        except (ValueError, OSError) as error:
            self._audit.record("request_rejected")
            raise ValueError("Request denied: invalid operation, authority or workspace file") from error
        request = ApprovalRequest(uuid4().hex, command, 0)
        if command.level == "L2":
            from .codex_guard import review_outcome
            if self._reviewer is None:
                review = review_outcome(command)
            else:
                try:
                    review = "allowed" if self._reviewer(command) is True else "denied"
                except Exception:
                    review = "unavailable"
            self._audit.record("review_" + review, request)
            if review not in {"allowed", "unconfigured"}:
                return self._result(request, "denied", "Automatic review declined this request", None)
            request = self._approvals.issue(command, min(60, policy.approval_ttl_seconds) if name == "reviewed_run_test" else policy.approval_ttl_seconds, request_id=request.request_id)
            self._audit.record("approval_requested", request)
            argv = list(command.argv)
            if name == "write_file":
                argv.append("create" if command.revision == "new" else "replace sha256:" + command.revision)
            if name == "reviewed_run_test":
                argv.append("sha256:" + command.revision)
            return {"type": "tool.approval_requested", "payload": {
                "request_id": request.request_id, "name": name, "argv": argv, "level": command.level,
            }}
        self._audit.record("auto_allowed", request)
        return self._execute(request)

    def _result(self, request, status, output, code):
        self._audit.record(status, request, output=output, exit_code=code)
        return {"type": "tool.result", "payload": {"request_id": request.request_id, "name": request.command.name,
                "level": request.command.level, "status": status, "output": output, "exit_code": code}}

    def _execute(self, request):
        try:
            outcome = execute(request.command, self._workspace)
        except WorkspaceConflict as error:
            return self._result(request, "error", str(error), None)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            # Host errors may include private paths and process arguments.
            return self._result(request, "error", "Tool unavailable or workspace access denied", None)
        return self._result(request, "ok" if outcome.exit_code == 0 else "error", outcome.output, outcome.exit_code)

    def decide(self, request_id: str, approved: bool) -> dict:
        if type(approved) is not bool:
            raise ValueError("Tool approval requires a boolean decision")
        try:
            request = self._approvals.consume(request_id)
        except ValueError:
            self._audit.record("approval_rejected")
            raise
        if not approved:
            return self._result(request, "denied", "Declined by user", None)
        try:
            policy = load_policy(self._policy_path)
        except ValueError:
            return self._result(request, "error", "Local policy unavailable", None)
        if not policy.permits(request.command):
            return self._result(request, "denied", "Tool access revoked", None)
        self._audit.record("approved", request)
        return self._execute(request)

    def close(self):
        self._closed = True
        self._approvals.close()


def serve_stdio():
    session = GatewaySession()
    try:
        while line := sys.stdin.buffer.readline(MAX_FRAME + 1):
            if len(line) > MAX_FRAME or not line.endswith(b"\n"):
                return 1
            try:
                data = json.loads(line)
                if isinstance(data, dict) and data.keys() in ({"name"}, {"name", "arguments"}):
                    event = session.request(**data)
                elif isinstance(data, dict) and data.keys() == {"request_id", "approved"}:
                    event = session.decide(**data)
                else:
                    raise ValueError("Unknown service request")
            except (OSError, ValueError, UnicodeError, RecursionError):
                event = {"type": "error", "payload": {"message": "Tool request denied or unavailable"}}
            sys.stdout.buffer.write(json.dumps(event, ensure_ascii=False).encode() + b"\n")
            sys.stdout.buffer.flush()
    finally:
        session.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(serve_stdio())
