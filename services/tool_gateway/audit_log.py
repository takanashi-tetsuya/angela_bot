"""Private append-only command, decision and outcome records."""
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import stat

from .approval_manager import ApprovalRequest


class AuditLog:
    def __init__(self, path: Path):
        self.path = path

    def record(self, action: str, request: ApprovalRequest | None = None, *, output="", exit_code=None):
        event = {"time": datetime.now(timezone.utc).isoformat(), "action": action}
        if request:
            command = request.command
            if request.task_id:
                event.update(task_id=request.task_id, execution_id=request.execution_id)
            event.update(request_id=request.request_id, name=command.name, level=command.level,
                         argv=command.audit_argv, sandbox=command.sandbox)
            if command.name == "write_file":
                event["before_revision"] = command.revision
                event["after_revision"] = sha256(command.argv[2].encode()).hexdigest()
            if action in {"ok", "error", "denied"}:
                event["exit_code"] = exit_code
                if command.name in {"read_file", "reviewed_run_test"} and output:
                    event["output_sha256"] = sha256(output.encode()).hexdigest()
                else:
                    event["output"] = output
        self._append(event)

    def manual_denial(self, request_id, name):
        self._append({"time": datetime.now(timezone.utc).isoformat(), "action": "denied",
                      "request_id": request_id, "name": name, "level": "L3", "argv": [name],
                      "exit_code": None, "output": "Manual workflow required"})

    def record_sandbox(self, action: str, **fields) -> None:
        event = {"time": datetime.now(timezone.utc).isoformat(), "action": action, **fields}
        self._append(event)

    def _append(self, event):
        payload = (json.dumps(event, separators=(",", ":")) + "\n").encode("utf-8")
        self.path.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(self.path, flags, 0o600)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
                    or info.st_nlink != 1):
                raise PermissionError("Tool audit requires a single-link private regular file")
            if os.write(fd, payload) != len(payload):
                raise OSError("Incomplete tool audit record")
        finally:
            os.close(fd)
