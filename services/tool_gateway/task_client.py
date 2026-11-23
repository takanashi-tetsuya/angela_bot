"""Separate inherited IPC capabilities for operator control and a single task's execution."""
import os

from .client import GatewayClient
from .task_ledger import identifier


class _Pipe(GatewayClient):
    def __init__(self, *role):
        super().__init__()
        self._service_args = ("-m", "services.tool_gateway.task_server", str(os.getpid()), *role)

    def call(self, method, **fields):
        return self._exchange({"method": method, **fields})["payload"]["value"]


class TaskGatewayClient:
    def __init__(self, task_id):
        self.task_id = identifier(task_id)
        self._pipe = _Pipe("worker", self.task_id)

    def run(self, task_id, execution_id, name, arguments):
        return self._pipe.call("run", task_id=task_id, execution_id=execution_id, name=name, arguments=arguments)

    def receipt(self, task_id, execution_id):
        return self._pipe.call("receipt", task_id=task_id, execution_id=execution_id)

    def close(self):
        self._pipe.close()


class TaskGatewayAdmin:
    def __init__(self):
        self._pipe = _Pipe("operator")

    def register(self, task_id, grants, expires_at):
        return self._pipe.call("register", task_id=task_id, grants=grants, expires_at=expires_at)

    def decide(self, task_id, execution_id, request_id, approved):
        return self._pipe.call("decide", task_id=task_id, execution_id=execution_id,
                               request_id=request_id, approved=approved)

    def revoke(self, task_id):
        return self._pipe.call("revoke", task_id=task_id)

    def inspect(self, task_id, execution_id):
        """Inspect a durable execution after cancellation or expiry without reinstating grants."""
        return self._pipe.call("inspect", task_id=task_id, execution_id=execution_id)

    def suspend(self, task_id):
        return self._pipe.call("suspend", task_id=task_id)

    def resume(self, task_id):
        return self._pipe.call("resume", task_id=task_id)

    def close(self):
        self._pipe.close()
