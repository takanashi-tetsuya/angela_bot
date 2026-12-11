"""Reminders and scheduled research, stored in the Mind task table."""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from angela.domain import ToolResult
from angela.infra import clock
from angela.mind.store import MindStore

from .base import Tool, ToolContext, as_json, params


def parse_when(value: str, zone: ZoneInfo, now: datetime) -> datetime:
    text = value.strip()
    if text.startswith("+") and text[1:].isdigit():
        return now + timedelta(minutes=int(text[1:]))
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=zone)


def schedule_tools(store: MindStore, zone: ZoneInfo) -> list[Tool]:
    async def schedule(args: dict, context: ToolContext) -> ToolResult:
        now = clock.utcnow()
        try:
            run_at = parse_when(str(args["when"]), zone, now)
        except ValueError:
            return ToolResult("error: `when` must be ISO 8601 like 2026-05-01T09:00 or +minutes like +30")
        if run_at < now - timedelta(minutes=1):
            return ToolResult("error: that time is in the past")
        every = int(args.get("every_minutes") or 0)
        task = store.add_task(str(args["kind"]), str(args["text"]), run_at,
                              interval_seconds=every * 60 if every else None,
                              created_by="angela" if context.background else "owner")
        return ToolResult(as_json({"scheduled": task.describe(zone)}))

    async def list_tasks(_: dict, __: ToolContext) -> ToolResult:
        tasks = store.active_tasks()
        return ToolResult("\n".join(task.describe(zone) for task in tasks) if tasks else "no scheduled tasks")

    async def cancel(args: dict, _: ToolContext) -> ToolResult:
        return ToolResult("cancelled" if store.cancel_task(int(args["id"])) else "no active task with that id")

    return [
        Tool("schedule_task",
             "Schedule a reminder (a message to the owner at that time) or research (you look something up "
             "then and report back). Times without an offset are the owner's local time.",
             params({"kind": {"type": "string", "enum": ["reminder", "research"]},
                     "text": {"type": "string", "description": "Reminder text, or the research question."},
                     "when": {"type": "string", "description": "ISO 8601 local time, or +N for N minutes from now."},
                     "every_minutes": {"type": "integer", "minimum": 0,
                                       "description": "Repeat interval; 0 or absent for once."}},
                    required=["kind", "text", "when"]), schedule, side_effects=True),
        Tool("list_tasks", "List active reminders and scheduled research.", params({}), list_tasks),
        Tool("cancel_task", "Cancel a scheduled task by id.", params({"id": {"type": "integer"}}), cancel, side_effects=True),
    ]
