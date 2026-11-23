"""Execute a committed step, verify its receipt and checkpoint evidence before advancing."""
import asyncio
import time

from services.tool_gateway import draft_model
from services.tool_gateway.task_client import TaskGatewayAdmin, TaskGatewayClient
from .context_builder import build_context
from .verifier import verify_result


def gateway_grants(task):
    # One target may appear in more than one role. Never merge conflicting standing grants.
    grants = []
    for item in task["scope"]:
        grant = {"name": item["tool"], "arguments": item["arguments"], "standing": item.get("standing", False)}
        if grant not in grants:
            grants.append(grant)
    return grants


class Dispatcher:
    def __init__(self, store, notes, *, worker_client=TaskGatewayClient, admin_client=TaskGatewayAdmin,
                 workers=None, generator=draft_model.generate):
        self.store = store
        self.notes = notes
        self.worker_client = worker_client
        self.admin_client = admin_client
        self.workers = workers
        self.generator = generator

    async def admin(self, method, *args):
        pipe = self.admin_client()
        try:
            return await asyncio.to_thread(getattr(pipe, method), *args)
        finally:
            await asyncio.to_thread(pipe.close)

    async def register(self, task):
        await self.admin("register", task["id"], gateway_grants(task), task["expires_at"])

    async def _dispatch(self, claim, task):
        await self.register(task)
        if not self.store.is_active(claim):
            return None
        if claim.approved is not None:
            return await self.admin("decide", claim.task_id, claim.execution_id, claim.preview["request_id"], claim.approved)
        pipe = self.worker_client(claim.task_id)
        try:
            # The gateway's idempotency ledger also covers a daemon crash while waiting for IPC.
            return await asyncio.to_thread(pipe.run, claim.task_id, claim.execution_id, claim.tool, claim.arguments)
        finally:
            await asyncio.to_thread(pipe.close)

    async def execute(self, claim):
        try:
            async with asyncio.timeout(max(0, claim.deadline_at - time.time())):
                await self._execute(claim)
        except TimeoutError:
            self.store.fail(claim, "工作項目超過執行時限。請從 Gateway 回執核對最後一項操作。")
        except Exception as exc:
            # Provider and tool exceptions can include private data. Do not publish raw strings.
            self.store.fail(claim, f"工作項目未能驗證（{type(exc).__name__}）。請檢查任務紀錄及本機服務。")

    async def _execute(self, claim):
        task = self.store.get(claim.owner, claim.task_id)
        self.notes.register_task(claim.owner, claim.task_id, task["created_at"])
        step = next(s for s in task["steps"] if s["id"] == claim.step_id)
        prefs = self.notes.preferences(claim.owner, claim.task_id)
        context = build_context(task, step, preferences=prefs)
        prior = self.notes.by_execution(claim.owner, claim.task_id, claim.execution_id)
        if prior is not None:
            self._checkpoint(claim, prior)
            return
        event = await self._dispatch(claim, task)
        if event is None or not self.store.is_active(claim):
            return
        if event["type"] == "tool.approval_requested":
            self.store.await_approval(claim, event["payload"])
            return

        previous = self.store.previous_result(claim) or {}
        draft = None
        if (task.get("use_model") and context.role == "coding" and context.tool == "read_file"
                and context.arguments["path"].endswith(".py") and event["payload"]["status"] == "ok"):
            draft = await self.generator(context.goal, context.arguments["path"], event["payload"]["output"],
                                         lambda amount: self.store.reserve_tokens(claim, amount))
        report = verify_result(context, event, previous_digest=previous.get("digest"), workers=self.workers,
                               code_generator=(lambda *_: draft) if draft is not None else None)
        if task.get("condition"):
            from .verifier import verify_condition
            report["goal_met"] = verify_condition(task["condition"], event)
        if not self.store.is_active(claim):
            return
        if event["payload"]["status"] != "ok":
            # Only fixed Gateway outcomes can explain a failure in the notification.
            output = event["payload"].get("output", "")
            if "indeterminate" in output.lower():
                report["summary"] = "執行時服務中斷，結果不確定。需人工核對，系統不會重送。"
            elif event["payload"]["status"] == "denied":
                report["summary"] = "Gateway 或使用者拒絕了該項操作。"
        self.notes.record(claim.owner, claim.task_id, claim.execution_id, report,
                          notify_interval=task["notification_interval"])
        self._checkpoint(claim, self.notes.by_execution(claim.owner, claim.task_id, claim.execution_id))

    def _checkpoint(self, claim, report):
        if report["verified"]:
            self.store.finish(claim, report)
        else:
            self.store.fail(claim, report["summary"])
