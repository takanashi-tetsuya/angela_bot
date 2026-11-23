"""Tool gateway used by one authenticated desktop connection."""
from collections.abc import Callable
from pathlib import Path
import subprocess
from time import monotonic

from packages.protocol.contracts.paths import application_home

from .approval_manager import ApprovalManager
from .audit_log import AuditLog
from .command_executor import execute
from .policy_engine import load_policy


class GatewaySession:
    """Scope approvals to this connection; closing the connection discards pending grants."""

    def __init__(self, *, policy_path: Path | None = None, audit_path: Path | None = None,
                 clock: Callable[[], float] = monotonic):
        self._policy_path = policy_path
        self._approvals = ApprovalManager(clock)
        self._audit = AuditLog(audit_path or application_home() / "logs/tool_gateway.jsonl")

    def request(self, name: str) -> dict:
        policy = load_policy(self._policy_path)
        try:
            request = self._approvals.issue(policy.command(name), policy.approval_ttl_seconds)
        except ValueError:
            self._audit.record("request_rejected")
            raise
        self._audit.record("approval_requested", request)
        return {"type": "tool.approval_requested", "payload": {
            "request_id": request.request_id, "name": request.command.name, "argv": list(request.command.argv),
        }}

    def decide(self, request_id: str, approved: bool) -> dict:
        if type(approved) is not bool:
            raise ValueError("Tool approval requires a boolean decision")
        try:
            request = self._approvals.consume(request_id)
        except ValueError:
            self._audit.record("approval_rejected")
            raise
        command = request.command
        status, output = "denied", ""
        if approved:
            try:
                policy = load_policy(self._policy_path)
            except ValueError:
                policy = None
                status, output = "error", "Local tool policy is unavailable"
            if policy and command.name in policy.allowed and policy.command(command.name) == command:
                self._audit.record("approved", request)
                try:
                    output = execute(command)
                    status = "ok"
                except (OSError, subprocess.SubprocessError, UnicodeError):
                    status, output = "error", "Tool execution failed"
        self._audit.record(status, request)
        return {"type": "tool.result", "payload": {
            "request_id": request.request_id, "name": command.name, "status": status, "output": output,
        }}

    def close(self) -> None:
        self._approvals.close()
