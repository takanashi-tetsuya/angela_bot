"""Private pipe, with the operator or task identity fixed before reading any input."""
import ctypes
import json
import os
import signal
import sqlite3
import sys

from packages.protocol.contracts.paths import application_home

from .server import MAX_FRAME
from .task_execution import ScopedGateway
from .task_ledger import identifier


def _bind_parent(pid):
    # PR_SET_PDEATHSIG is Linux-specific, like this Podman/Codex gateway.
    # Unwind Python cleanup on TERM. A killed dispatcher cannot leave a usable
    # operator capability behind, even if another process inherited a pipe fd.
    def terminate(_signal, _frame):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, terminate)
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGTERM, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "Unable to bind the Gateway to its owner")
    if os.getppid() != pid:
        raise SystemExit(1)


def serve(role, task_id=None):
    home = application_home()
    gateway = ScopedGateway(home)
    if role == "operator" and task_id is None:
        handlers = {"register": gateway.register, "decide": gateway.decide, "suspend": gateway.suspend,
                    "resume": gateway.resume, "revoke": gateway.revoke, "inspect": gateway.inspect}
    elif role == "worker":
        task_id = identifier(task_id)
        handlers = {"run": gateway.run, "receipt": gateway.receipt}
    else:
        raise ValueError("Invalid task gateway role")
    while line := sys.stdin.buffer.readline(MAX_FRAME + 1):
        if len(line) > MAX_FRAME or not line.endswith(b"\n"):
            return 1
        try:
            data = json.loads(line)
            if not isinstance(data, dict) or (role == "worker" and data.get("task_id") != task_id):
                raise ValueError("Task scope mismatch")
            method = handlers[data.pop("method")]
            result = method(**data)
            response = {"type": "reply", "payload": {"value": result}}
        except (OSError, KeyError, TypeError, ValueError, sqlite3.Error, RecursionError):
            response = {"type": "error", "payload": {"message": "Task Gateway denied the request or is unavailable"}}
        sys.stdout.buffer.write(json.dumps(response, ensure_ascii=False).encode() + b"\n")
        sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    _bind_parent(int(sys.argv[1]))
    raise SystemExit(serve(*sys.argv[2:]))
