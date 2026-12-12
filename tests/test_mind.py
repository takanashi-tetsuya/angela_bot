import asyncio
from datetime import timedelta

from angela.domain import Identity, Inbound, Reply, Voice, VoiceOptions
from angela.infra import clock
from angela.mind.store import GIVE_UP_AFTER
from angela.tools.schedule import parse_when

from .conftest import FakeLLM, RecordingChannel, call, make_config, respond
from .helpers import build_app, live_context


class Inbox:
    def __init__(self, fail: bool = False):
        self.replies = []
        self.fail = fail

    async def __call__(self, reply: Reply):
        if self.fail:
            raise ConnectionError("offline")
        self.replies.append(reply)


async def test_reminder_is_delivered_and_finished(config, memory):
    llm = FakeLLM(respond("tea"))
    app = build_app(config, llm, memory)
    inbox = Inbox()
    app.assistant.s.notifier.register_push("telegram", inbox)
    store = app.assistant.s.mind
    task = store.add_task("reminder", "tea", clock.utcnow() - timedelta(seconds=1))
    await app.mind.step()
    assert [r.text for r in inbox.replies] == ["tea"]
    assert store.active_tasks() == []
    finished = store.task(task.id)
    assert finished.status == "completed" and finished.last_result == "delivered via telegram"


async def test_reminder_uses_the_exact_text_without_a_model(config, memory):
    app = build_app(config, FakeLLM(), memory)
    inbox = Inbox()
    app.assistant.s.notifier.register_push("desktop", inbox)
    task = app.assistant.s.mind.add_task("reminder", "drink water", clock.utcnow())
    await app.mind.run_task(task)
    assert inbox.replies[0].text == "drink water"


async def test_proactive_voice_and_retried_research_keep_the_selected_tone(tmp_path):
    config = make_config(tmp_path, mind={"quiet_hours": ""})
    llm = FakeLLM(call("reflect", thought="考え事", message="元気？", voice="happy", voice_intensity=0.3),
                  call("respond", text="調べたよ", emotion="happy", voice="surprised"))
    app = build_app(config, llm)
    app.assistant.voices = VoiceOptions(("neutral", "happy", "surprised"))
    inbox = Inbox()
    app.assistant.s.notifier.register_push("desktop", inbox)
    store = app.assistant.s.mind
    store.ensure_system_task("reflection", 120, clock.utcnow())
    await app.mind.run_task(store.system_task("reflection"))
    assert inbox.replies[0].voice == Voice("happy", 0.3)
    inbox.fail = True
    task = store.add_task("research", "news", clock.utcnow())
    await app.mind.run_task(task)
    inbox.fail = False
    await app.mind.run_task(store.task(task.id))
    assert inbox.replies[1].voice == Voice("surprised", 0.75)
    assert len(llm.requests) == 2
    await app.close()


async def test_undelivered_reminder_waits_and_keeps_its_message(config, memory):
    llm = FakeLLM(respond("medicine"))
    app = build_app(config, llm, memory)
    store = app.assistant.s.mind
    task = store.add_task("reminder", "medicine", clock.utcnow() - timedelta(seconds=1))
    await app.mind.step()  # no app is connected
    waiting = store.task(task.id)
    assert waiting.status == "waiting" and waiting.attempts == 1 and waiting.draft == "medicine"
    assert timedelta(seconds=50) < waiting.next_run_at - clock.utcnow() <= timedelta(minutes=1)
    inbox = Inbox()
    app.assistant.s.notifier.register_push("telegram", inbox)
    await app.mind.run_task(waiting)  # retry: delivered, and the model is not asked again
    assert [r.text for r in inbox.replies] == ["medicine"]
    assert llm.requests == []
    assert store.task(task.id).status == "completed"


async def test_delivery_retries_back_off_then_fail_and_are_reported(config, memory):
    app = build_app(config, FakeLLM(respond("ごめん、昨日のリマインダーが届かなかったの。")), memory)
    store = app.assistant.s.mind
    app.assistant.s.notifier.register_push("telegram", Inbox(fail=True))
    task = store.add_task("reminder", "call the bank", clock.utcnow() - timedelta(seconds=1))
    await app.mind.run_task(task)
    delays = []
    for _ in range(4):
        current = store.task(task.id)
        delays.append(round((current.next_run_at - clock.utcnow()).total_seconds() / 60))
        store.retry(store.start(current, clock.utcnow()), "offline", clock.utcnow())
    assert delays == [1, 5, 15, 60]
    current = store.task(task.id)
    store.start(current, clock.utcnow())
    assert store.retry(current, "offline", current.due_at + GIVE_UP_AFTER) == "failed"
    assert store.task(task.id).status == "failed"
    # The next owner turn is told about it, once.
    llm = app.assistant.s.llm
    await app.assistant.handle(Inbound(Identity("telegram", "42"), "おはよう"), RecordingChannel())
    assert "call the bank" in live_context(llm.requests[-1])
    assert store.unreported_failures() == []


async def test_repeating_task_moves_forward(config, memory):
    app = build_app(config, FakeLLM(respond("x")), memory)
    store = app.assistant.s.mind
    start = clock.utcnow() - timedelta(minutes=5)
    task = store.add_task("reminder", "stretch", start, interval_seconds=3600)
    store.complete(store.start(task, clock.utcnow()), "ok", clock.utcnow())
    moved = store.task(task.id)
    assert moved.status == "pending" and moved.next_run_at > clock.utcnow()
    assert abs((moved.next_run_at - start).total_seconds() - 3600) < 1


async def test_running_tasks_are_due_again_after_a_restart(config, memory):
    app = build_app(config, FakeLLM(), memory)
    store = app.assistant.s.mind
    task = store.start(store.add_task("research", "news", clock.utcnow()), clock.utcnow())
    assert store.recover() == 1
    assert store.task(task.id).status == "pending"


async def test_schedule_tool_creates_a_task(config, memory):
    llm = FakeLLM(call("schedule_task", kind="reminder", text="call mom", when="+30"), respond("了解"))
    app = build_app(config, llm, memory)
    await app.assistant.handle(Inbound(Identity("telegram", "42"), "remind me"), RecordingChannel())
    tasks = app.assistant.s.mind.active_tasks()
    assert [t.text for t in tasks] == ["call mom"] and tasks[0].created_by == "owner"


def test_parse_when_uses_the_owner_zone(config):
    now = clock.utcnow()
    assert parse_when("+10", config.owner.zone, now) == now + timedelta(minutes=10)
    local = parse_when("2030-01-01T09:00", config.owner.zone, now)
    assert local.utcoffset() == timedelta(hours=9)


async def test_reflection_is_an_agent_turn_and_respects_outreach_limits(tmp_path, memory):
    config = make_config(tmp_path, mind={"quiet_hours": "", "max_daily_outreach": 1, "outreach_cooldown_minutes": 0})
    llm = FakeLLM(call("note_add", text="Owner seems busy this week", source="inferred"),
                  call("reflect", thought="考え事", message="元気？"),
                  call("reflect", thought="また", message="もう一度"))
    app = build_app(config, llm, memory)
    inbox = Inbox()
    app.assistant.s.notifier.register_push("telegram", inbox)
    store = app.assistant.s.mind
    store.ensure_system_task("reflection", 120, clock.utcnow())
    reflection = store.system_task("reflection")
    await app.mind.run_task(reflection)
    assert "sent" in store.task(reflection.id).last_result
    await app.mind.run_task(store.task(reflection.id))
    assert "held" in store.task(reflection.id).last_result
    assert [r.text for r in inbox.replies] == ["元気？"]
    assert store.recent_thoughts() == ["考え事", "また"]
    assert [n.text for n in app.assistant.s.notes.active()] == ["Owner seems busy this week"]
    assert "note_add" in [t["function"]["name"] for t in llm.requests[0]["tools"]]


async def test_owner_talking_moves_reflection_to_the_idle_time(config, memory):
    app = build_app(config, FakeLLM(respond("うん")), memory)
    store = app.assistant.s.mind
    store.ensure_system_task("reflection", 120, clock.utcnow())
    await app.assistant.handle(Inbound(Identity("telegram", "42"), "今日は疲れた"), RecordingChannel())
    due = store.system_task("reflection").next_run_at - clock.utcnow()
    assert timedelta(minutes=19) < due <= timedelta(minutes=20)


async def test_mind_off_skips_reflection(config, memory):
    app = build_app(config, FakeLLM(), memory)
    app.assistant.s.mind.set_setting("mind_enabled", "0")
    result, message = await app.mind.reflect()
    assert result.startswith("skipped") and not message


class GatedLLM(FakeLLM):
    """Holds request number ``gate`` (counting from 0) until released, so an owner turn can arrive meanwhile."""

    def __init__(self, *script, gate: int):
        super().__init__(*script)
        self.gate = gate
        self.calls = 0
        self.waiting = asyncio.Event()
        self.release = asyncio.Event()

    async def complete(self, task, messages, *, tools=None, json_schema=None, max_tokens=None, temperature=None):
        number = self.calls
        self.calls += 1
        if number == self.gate:
            self.waiting.set()
            await self.release.wait()
        return await super().complete(task, messages, tools=tools)


async def test_owner_turn_preempts_background_work_which_resumes_without_repeating_tools(config, memory):
    llm = GatedLLM(call("note_add", text="research topic: rockets", source="owner"),
                   respond("こんにちは"), respond("調べたよ：ロケットの話"), gate=1)
    app = build_app(config, llm, memory)
    inbox = Inbox()
    app.assistant.s.notifier.register_push("telegram", inbox)
    store = app.assistant.s.mind
    task = store.add_task("research", "rockets", clock.utcnow() - timedelta(seconds=1))
    background = asyncio.create_task(app.mind.run_task(task))
    await llm.waiting.wait()  # step one (a tool call) is done; step two is waiting for the model
    channel = RecordingChannel()
    await app.assistant.handle(Inbound(Identity("telegram", "42"), "やあ"), channel)
    await background
    assert channel.sent == ["こんにちは"]
    assert store.task(task.id).status == "pending"  # it gave way and is due again
    assert app.assistant.s.events.running_for_task(task.id) is not None
    await app.mind.step()
    assert [r.text for r in inbox.replies] == ["調べたよ：ロケットの話"]
    assert store.task(task.id).status == "completed"
    assert len(app.assistant.s.notes.active()) == 1  # the tool call that finished was not repeated
    resumed = llm.requests[-1]["messages"]
    assert resumed[-1] == {"role": "tool", "tool_call_id": "call_note_add", "content": "added note #1"}


def test_migrations_keep_tasks_and_add_states(tmp_path):
    import sqlite3
    from importlib import resources

    from angela.infra.db import Database

    path = tmp_path / "old.sqlite"
    conn = sqlite3.connect(path)
    conn.executescript(resources.files("angela.infra.migrations").joinpath("001_initial.sql").read_text())
    conn.execute("INSERT INTO tasks(kind, text, next_run_at, created_by, created_at) "
                 "VALUES ('reminder', 'call mom', '2026-12-12T00:00:00+00:00', 'owner', '2026-12-11T00:00:00+00:00')")
    conn.execute("INSERT INTO tasks(kind, text, next_run_at, created_by, active, created_at) "
                 "VALUES ('reminder', 'done', '2026-12-10T00:00:00+00:00', 'owner', 0, '2026-12-09T00:00:00+00:00')")
    conn.execute("PRAGMA user_version=1")
    conn.commit()
    conn.close()
    db = Database(path)
    rows = db.all("SELECT text, status FROM tasks ORDER BY id")
    assert [(r["text"], r["status"]) for r in rows] == [("call mom", "pending"), ("done", "completed")]
    db.execute("INSERT INTO tasks(kind, text, next_run_at, created_by, created_at) "
               "VALUES ('glance', 'glance', '2026-12-12T00:00:00+00:00', 'system', '2026-12-11T00:00:00+00:00')")
    assert db.conn.execute("PRAGMA user_version").fetchone()[0] == 6
    db.close()

