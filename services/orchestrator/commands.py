"""Shared human command syntax for the terminal and the authenticated desktop."""
import argparse
from datetime import datetime
import json
from uuid import uuid4


class CommandError(ValueError):
    pass


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise CommandError(message)


def parser(*, desktop=False):
    p = Parser(prog="/task" if desktop else "angela-agent", add_help=not desktop)
    sub = p.add_subparsers(dest="op", required=True)
    def command(name, help):
        return sub.add_parser(name, help=help, add_help=not desktop)
    if not desktop:
        serve = command("serve", "Run the standalone local scheduler")
        serve.add_argument("--concurrency", type=int, default=3)
        command("unit", "Print a systemd user unit for this installation")
    create = command("create", "Plan a task using just the explicitly selected sources and tools")
    create.add_argument("goal", help="Task goal, quoted if it contains spaces")
    create.add_argument("--request-id", help="Reuse this operator-chosen ID when retrying the same submission")
    create.add_argument("--read", action="append", default=[], metavar="PATH")
    create.add_argument("--review", action="append", default=[], metavar="PYTHON_FILE")
    create.add_argument("--watch", action="append", default=[], metavar="PATH")
    create.add_argument("--docs", action="append", default=[], metavar="URL")
    create.add_argument("--issue", action="append", default=[], metavar="URL")
    create.add_argument("--test", action="append", default=[], metavar="PYTHON_FILE")
    create.add_argument("--write", action="append", nargs=2, default=[], metavar=("PATH","FULL_TEXT"))
    create.add_argument("--grant", action="append", default=[], metavar="JSON", help="Exact typed grant with tool, arguments and optional role/standing")
    create.add_argument("--standing-read", action="store_true", help="Grant recurring read access to each explicitly named official URL until expiry")
    create.add_argument("--use-model", action="store_true", help="Allow bounded local draft generation on the reviewed Python source")
    create.add_argument("--remember-result", action="store_true", default=argparse.SUPPRESS,
                        help="Save verified receipts from the completed task in your long-term memory")
    create.add_argument("--every", type=int, dest="interval_seconds", metavar="SECONDS")
    create.add_argument("--runs", type=int, dest="max_runs", default=1)
    create.add_argument("--on", dest="event_key", metavar="EVENT")
    condition = create.add_mutually_exclusive_group()
    condition.add_argument("--until-text", help="Complete when this exact text is present in the selected source")
    condition.add_argument("--until-state", choices=("open","closed"), help="Complete when the selected GitHub issue has this state")
    create.add_argument("--at", metavar="ISO_TIME", help="First wake time; include timezone")
    create.add_argument("--after", action="append", default=[], dest="dependencies", metavar="TASK_ID")
    create.add_argument("--ttl", type=int, default=86400, help="Scope lifetime in seconds")
    create.add_argument("--priority", type=int, default=0)
    create.add_argument("--tokens", type=int, dest="max_tokens", default=8192)
    create.add_argument("--seconds", type=int, dest="deadline_seconds", default=300, help="Cumulative active work time budget")
    create.add_argument("--notify-every", type=int, dest="notification_interval", default=0)
    listing = command("list", "List tasks and their current states")
    listing.add_argument("--after", metavar="TASK_ID")
    listing.add_argument("--limit", type=int, default=100)
    for name in ("show","pause","resume","cancel","notes"):
        cmd = command(name, f"{name.capitalize()} a task")
        cmd.add_argument("task_id")
    for name in ("approve","deny"):
        cmd = command(name, "Decide one exact pending operation")
        cmd.add_argument("task_id")
        cmd.add_argument("execution_id")
        cmd.add_argument("request_id")
    receipt = command("receipt", "Inspect the durable Gateway receipt, including an interrupted operation")
    receipt.add_argument("task_id")
    receipt.add_argument("execution_id")
    feedback = command("feedback", "Record an explicit task-scoped working preference")
    feedback.add_argument("task_id")
    feedback.add_argument("preference")
    feedback.add_argument("--future", action="store_true", help="Apply this working preference to new tasks belonging to the same operator")
    for name in ("remember","recall"):
        cmd = command(name, "Store or retrieve a verified experience from task memory")
        cmd.add_argument("task_id")
        cmd.add_argument("note_id")
    wake = command("wake", "Deliver a deduplicated external event")
    wake.add_argument("event_key")
    wake.add_argument("event_id")
    events = command("events", "Read task journal entries after a cursor")
    events.add_argument("--after", type=int, default=0)
    return p


def parse(argv, *, desktop=False):
    args = vars(parser(desktop=desktop).parse_args(argv))
    op = args.pop("op")
    if op != "create":
        return op, {k: v for k, v in args.items() if v is not None}
    if args["request_id"] is None:
        args["request_id"] = uuid4().hex
    for flag, kind in (("until_text", "contains"), ("until_state", "issue_state")):
        value = args.pop(flag)
        if value is not None:
            args["condition"] = {"kind": kind, "value": value}
    grants = []
    def add(tool, arguments, role, standing=False):
        grants.append(dict(tool=tool, arguments=arguments, role=role, standing=standing))
    standing = args.pop("standing_read")
    recurring = bool(args["event_key"] or args["interval_seconds"])
    for flag, role in (("read","research"), ("review","coding"), ("watch","monitoring")):
        for path in args.pop(flag):
            add("read_file", {"path": path}, role)
    for flag, tool in (("docs","fetch_url"), ("issue","fetch_issue")):
        for url in args.pop(flag):
            add(tool, {"url": url}, "monitoring" if recurring else "research", standing)
    for path in args.pop("test"):
        add("run_tests", {"path": path}, "coding")
    for path, content in args.pop("write"):
        add("write_file", {"path": path, "content": content}, "coding")
    for entry in args.pop("grant"):
        grants.append(json.loads(entry))
    if not grants:
        raise CommandError("指定至少一項授權來源，例如 --read notes.md、--review app.py 或 --issue URL。")
    when = args.pop("at")
    if when:
        date = datetime.fromisoformat(when)
        if date.tzinfo is None:
            raise CommandError("--at needs an explicit time zone")
        args["next_wake"] = date.timestamp()
    args["grants"] = grants
    return op, args
