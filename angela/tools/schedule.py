"""Reminders and scheduled research, stored in the Mind task table."""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from angela.config import ToolsConfig
from angela.domain import ToolResult
from angela.infra import clock
from angela.mind.store import WORK_KINDS, MindStore

from .base import Tool, ToolContext, as_json, params


def parse_when(value: str, zone: ZoneInfo, now: datetime) -> datetime:
    text = value.strip()
    if text.startswith("+") and text[1:].isdigit():
        return now + timedelta(minutes=int(text[1:]))
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=zone)


def manage(store: MindStore, zone: ZoneInfo, action: str, task_id: int) -> str:
    try:
        task = store.task(task_id)
    except KeyError:
        return "その番号の予定は見つからないよ。"
    if task.created_by == "system":
        return "システムの予定は変更できないよ。"
    changes = {"pause": store.pause_task, "resume": store.resume_task, "cancel": store.cancel_task}
    if action == "show":
        return task.details(zone)
    if action in changes and changes[action](task_id):
        return store.task(task_id).details(zone)
    return "今の状態では変更できないよ。"


def schedule_tools(store: MindStore, zone: ZoneInfo, config: ToolsConfig) -> list[Tool]:
    kinds = [k for k in WORK_KINDS if (k != "weather" or config.weather) and (k != "public_search" or config.web)]

    async def schedule(args: dict, context: ToolContext) -> ToolResult:
        now = clock.utcnow()
        try:
            run_at = parse_when(str(args["when"]), zone, now)
        except ValueError:
            return ToolResult("error: `when` must be ISO 8601 like 2026-05-01T09:00 or +minutes like +30")
        if run_at < now - timedelta(minutes=1):
            return ToolResult("error: that time is in the past")
        every = int(args.get("every_minutes") or 0)
        kind, text = args["kind"], str(args["text"]).strip()
        if kind not in kinds:
            return ToolResult("error: unknown or disabled task kind")
        if context.background and (kind != "text" or every):
            return ToolResult("error: only a one-time text follow-up is available in the background")
        if kind in ("public_search", "weather") and text.casefold() not in context.owner_request.casefold():
            return ToolResult("error: use only the exact public query or city given by the owner")
        if context.background:
            run_at = max(run_at, now + timedelta(minutes=5))
        for existing in store.active_tasks():
            if (kind == existing.kind and text == existing.text and every * 60 == (existing.interval_seconds or 0)
                    and (context.background or abs((existing.next_run_at - run_at).total_seconds()) <= 5)):
                return ToolResult(as_json({"already_scheduled": existing.describe(zone)}))
        task = store.add_task(kind, text, run_at,
                              interval_seconds=every * 60 if every else None,
                              created_by="angela" if context.background else "owner")
        return ToolResult(as_json({"scheduled": task.describe(zone)}))

    async def list_tasks(_: dict, __: ToolContext) -> ToolResult:
        tasks = store.active_tasks(include_paused=True)
        return ToolResult("\n".join(task.describe(zone) for task in tasks) if tasks else "no scheduled tasks")

    async def cancel(args: dict, _: ToolContext) -> ToolResult:
        return ToolResult("cancelled" if store.cancel_task(int(args["id"])) else "no active task with that id")

    async def change(args: dict, _: ToolContext) -> ToolResult:
        return ToolResult(manage(store, zone, args["action"], int(args["id"])))

    return [
        Tool("schedule_task",
             "Schedule a verbatim reminder, research report, private text follow-up, or a public query/city "
             "quoted exactly from the owner. Background may schedule one-time text only.",
             params({"kind": {"type": "string", "enum": kinds},
                     "text": {"type": "string", "maxLength": 2000},
                     "when": {"type": "string", "description": "ISO 8601 local time, or +N for N minutes from now."},
                     "every_minutes": {"type": "integer", "minimum": 0,
                                       "description": "Repeat interval; 0 or absent for once."}},
                    required=["kind", "text", "when"]), schedule, side_effects=True),
        Tool("list_tasks", "List active and paused tasks.", params({}), list_tasks),
        Tool("cancel_task", "Cancel by id.", params({"id": {"type": "integer"}}),
             cancel, background=False, side_effects=True),
        Tool("manage_task", "Inspect progress, pause or resume.",
             params({"action": {"type": "string", "enum": ["show", "pause", "resume"]},
                     "id": {"type": "integer"}}), change, background=False, side_effects=True),
    ]
