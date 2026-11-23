"""Translate authenticated desktop controls and durable agent events at the Core boundary."""
import asyncio
from contextlib import suppress
import json
import shlex
from uuid import uuid4

from services.orchestrator.commands import parse
from services.orchestrator.ipc import request

HELP = ("/task create \"檢查計畫文件\" --read plan.md\n"
        "/task create \"追蹤進度\" --watch status.md --every 300 --runs 12\n"
        "/task list · /task show 任務ID · /task notes 任務ID\n"
        "/task pause 任務ID · /task resume 任務ID · /task cancel 任務ID")


def format_result(operation, result):
    if operation == "create":
        return f"已建立任務 {result['task_id']}，共 {result['steps']} 個工作項目。"
    if operation == "list":
        return "\n".join(f"{row['state']}　{row['goal']}\n{row['id']}" for row in result) or "目前沒有自主任務。"
    if operation == "notes":
        entries = []
        for note in result:
            lines = [note["summary"], note["source"], *note.get("excerpts", [])]
            lines.extend(filter(None, (note.get("suggestion"), note.get("proposal"), note["note_id"])))
            if note.get("memory_id"):
                lines.append("已保存至長期記憶。")
            entries.append("\n".join(lines))
        return "\n\n".join(entries) or "目前沒有新的研究筆記。"
    if operation == "show":
        progress = result["progress"]
        detail = [f"{result['goal']}　{result['state']}　{progress['finished']}/{progress['total']}", result["id"]]
        for step in result["steps"]:
            detail.append(f"{step['role']} · {step['tool']} · {step['status']}")
            if step["result"]:
                detail.append(step["result"].get("summary", step["result"].get("error", "")))
        if result.get("error"):
            detail.append(result["error"])
        return "\n".join(detail)
    return json.dumps(result, ensure_ascii=False, indent=2)


class DesktopTasks:
    def __init__(self, bus, chat, *, call=request):
        self.bus = bus
        self.chat = chat
        self.call = call
        self._feed = None
        self._sent = 0
        self._acked = 0
        self._wake = None
        self._command = None

    def start(self):
        self._feed = asyncio.create_task(self._watch())

    def message_received(self):
        # Coalesce closely spaced messages. The wake carries no private chat text.
        if self._wake is None or self._wake.done():
            self._wake = asyncio.create_task(self._message_wake())

    async def _message_wake(self):
        with suppress(OSError, ValueError):
            await self.call("wake", event_key="message", event_id=uuid4().hex)

    async def submit_command(self, text):
        if self._command and not self._command.done():
            await self.bus.publish("error", message="上一項任務管理指令仍在處理。")
            return
        self._command = asyncio.create_task(self.command(text))

    async def command(self, text):
        try:
            args = shlex.split(text)[1:]
            if not args or args == ["help"]:
                reply = HELP
            else:
                op, fields = parse(args, desktop=True)
                result = await self.call(op, **fields)
                reply = format_result(op, result)[:11000]
        except (OSError, ValueError) as exc:
            reply = str(exc)[:500]
        await self.bus.publish("agent.control_result", message=reply or "完成。")

    async def decision(self, payload):
        try:
            op = "approve" if payload["approved"] else "deny"
            await self.call(op, **{k: payload[k] for k in ("task_id","execution_id","request_id")})
        except (ValueError, OSError) as exc:
            await self.bus.publish("error", message=str(exc)[:500])

    async def acknowledge(self, sequence):
        if self._acked < sequence <= self._sent:
            with suppress(ValueError, OSError):
                await self.call("ack", sequence=sequence)
                self._acked = sequence

    async def _watch(self):
        after, synced = None, False
        while True:
            try:
                page = await self.call("feed", after=after)
                for row in page["events"]:
                    payload = row["payload"]
                    self._sent = max(self._sent, payload["sequence"])
                    if row["type"] == "agent.task_completed" and payload["notify"]:
                        # The notification still belongs to the operator when a model or a memory
                        # plugin is offline. No part of this projection is sent back to the worker.
                        try:
                            async with asyncio.timeout(2):
                                context = await self.chat.task_presentation_context()
                            if context.get("address"):
                                payload = dict(payload, message=f"{context['address']}，{payload['message']}")
                        except Exception:
                            pass
                    await self.bus.publish(row["type"], **payload)
                after = page["cursor"]
                if not synced:
                    cursor = ""
                    while True:
                        pending = await self.call("pending", after=cursor)
                        for preview in pending:
                            await self.bus.publish("agent.awaiting_approval", **preview, sequence=0,
                                                   message="這項工作仍在等待批准。", notify=True)
                        if len(pending) < 16:
                            break
                        cursor = pending[-1]["task_id"]
                    synced = True
                if len(page["events"]) < 16:
                    await asyncio.sleep(1.5)
            except (OSError, ValueError):
                synced = False
                await asyncio.sleep(3)

    async def close(self):
        jobs = [t for t in (self._feed,self._wake,self._command) if t is not None]
        for task in jobs:
            task.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
