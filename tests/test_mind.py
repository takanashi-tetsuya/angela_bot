from datetime import timedelta

from angela.domain import Reply
from angela.infra import clock
from angela.tools.schedule import parse_when

from .conftest import FakeLLM, call, make_config, respond
from .helpers import build_app


class Inbox:
    def __init__(self):
        self.replies = []

    async def __call__(self, reply: Reply):
        self.replies.append(reply)


async def test_reminder_is_delivered_and_finished(config, memory):
    llm = FakeLLM(respond("お茶の時間だよ！"))
    app = build_app(config, llm, memory)
    inbox = Inbox()
    app.assistant.s.notifier.register_push("telegram", inbox)
    store = app.assistant.s.mind
    task = store.add_task("reminder", "tea", clock.utcnow() - timedelta(seconds=1))
    for due in store.due_tasks(clock.utcnow()):
        await app.mind._run_task(due)
    assert [r.text for r in inbox.replies] == ["お茶の時間だよ！"]
    assert store.active_tasks() == []
    assert store.task(task.id).last_result == "telegram"


async def test_reminder_falls_back_to_its_text_when_the_model_is_down(config, memory):
    app = build_app(config, FakeLLM(), memory)
    inbox = Inbox()
    app.assistant.s.notifier.register_push("desktop", inbox)
    task = app.assistant.s.mind.add_task("reminder", "drink water", clock.utcnow())
    await app.mind._run_task(task)
    assert inbox.replies[0].text == "drink water"


async def test_repeating_task_moves_forward(config, memory):
    app = build_app(config, FakeLLM(respond("x")), memory)
    store = app.assistant.s.mind
    start = clock.utcnow() - timedelta(minutes=5)
    task = store.add_task("reminder", "stretch", start, interval_seconds=3600)
    store.finish_run(task, "ok", clock.utcnow())
    assert store.task(task.id).next_run_at > clock.utcnow()
    assert abs((store.task(task.id).next_run_at - start).total_seconds() - 3600) < 1


async def test_schedule_tool_creates_a_task(config, memory):
    llm = FakeLLM(call("schedule_task", kind="reminder", text="call mom", when="+30"), respond("了解"))
    app = build_app(config, llm, memory)
    from angela.domain import Identity, Inbound

    from .conftest import RecordingChannel
    await app.assistant.handle(Inbound(Identity("telegram", "42"), "remind me"), RecordingChannel())
    tasks = app.assistant.s.mind.active_tasks()
    assert [t.text for t in tasks] == ["call mom"] and tasks[0].created_by == "owner"


def test_parse_when_uses_the_owner_zone(config):
    now = clock.utcnow()
    assert parse_when("+10", config.owner.zone, now) == now + timedelta(minutes=10)
    local = parse_when("2030-01-01T09:00", config.owner.zone, now)
    assert local.utcoffset() == timedelta(hours=9)


async def test_reflection_respects_outreach_limits(tmp_path, memory):
    config = make_config(tmp_path, mind={"quiet_hours": "", "max_daily_outreach": 1, "outreach_cooldown_minutes": 0})
    llm = FakeLLM({"thought": "考え事", "message": "元気？"}, {"thought": "また", "message": "もう一度"})
    app = build_app(config, llm, memory)
    inbox = Inbox()
    app.assistant.s.notifier.register_push("telegram", inbox)
    assert "sent" in await app.mind.reflect()
    assert "held" in await app.mind.reflect()
    assert [r.text for r in inbox.replies] == ["元気？"]
    assert app.assistant.s.mind.recent_thoughts() == ["考え事", "また"]


async def test_mind_off_skips_reflection(config, memory):
    app = build_app(config, FakeLLM(), memory)
    app.assistant.s.mind.set_setting("mind_enabled", "0")
    assert (await app.mind.reflect()).startswith("skipped")


def test_migration_keeps_tasks_and_allows_glances(tmp_path):
    import sqlite3
    from importlib import resources

    from angela.infra.db import Database

    path = tmp_path / "old.sqlite"
    conn = sqlite3.connect(path)
    conn.executescript(resources.files("angela.infra.migrations").joinpath("001_initial.sql").read_text())
    conn.execute("INSERT INTO tasks(kind, text, next_run_at, created_by, created_at) "
                 "VALUES ('reminder', 'call mom', '2026-12-12T00:00:00+00:00', 'owner', '2026-12-11T00:00:00+00:00')")
    conn.execute("PRAGMA user_version=1")
    conn.commit()
    conn.close()
    db = Database(path)
    assert db.one("SELECT text FROM tasks")["text"] == "call mom"
    db.execute("INSERT INTO tasks(kind, text, next_run_at, created_by, created_at) "
               "VALUES ('glance', 'glance', '2026-12-12T00:00:00+00:00', 'system', '2026-12-11T00:00:00+00:00')")
    assert db.conn.execute("PRAGMA user_version").fetchone()[0] == 2
    db.close()
