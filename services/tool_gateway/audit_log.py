"""Private append-only diagnostic events with a fixed record schema."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat

from .approval_manager import ApprovalRequest


class AuditLog:
    def __init__(self, path: Path):
        self.path = path

    def record(self, action: str, request: ApprovalRequest | None = None) -> None:
        event = {"time": datetime.now(timezone.utc).isoformat(), "action": action}
        if request is not None:
            event.update(request_id=request.request_id, name=request.command.name, sandbox=request.command.sandbox)
        payload = (json.dumps(event, separators=(",", ":")) + "\n").encode("utf-8")
        self.path.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(self.path, flags, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise PermissionError("Tool audit requires a private regular file owned by the host account")
            if os.write(fd, payload) != len(payload):
                raise OSError("Incomplete tool audit record")
        finally:
            os.close(fd)
