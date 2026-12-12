import asyncio
from datetime import timedelta

import pytest

from angela.conversation.commands import run
from angela.domain import Identity, Inbound
from angela.infra import clock
from angela.tools import ToolContext
from angela.tools.base import Tool, ToolResult

from .conftest import FakeLLM, RecordingChannel, call, make_config, respond
from .helpers import build_app
from .test_mind import GatedLLM, Inbox

OWNER = Identity("telegram", "42")


@pytest.mark.parametrize("ending", [call("end_turn"), respond("第二報")])
async def test_progress_continues_and_never_repeats(config, memory, ending):
    llm = FakeLLM(call("send_message", text="第一報\n続き"), call("note_add", text="調査", source="inferred"),
                  call("send_message", text="第一報\n続き"), call("send_message", text="第二報"), ending)
    app = build_app(config, llm, memory)
    channel = RecordingChannel()
    await app.assistant.handle(Inbound(OWNER, "調べて"), channel)
    assert channel.sent == ["第一報\n続き", "第二報"]
    assert [m.text for m in app.assistant.s.history.recent(10)] == ["調べて", *channel.sent]
    assert len(app.assistant.s.notes.active()) == 1
    assert not app.assistant.s.events.running("owner")
    await app.close()
    assert memory.metadata[-1]["source_message_ids"] == "1"


async def test_reflection_can_follow_an_open_question_across_restart(tmp_path):
    config = make_config(tmp_path, mind={"quiet_hours": ""})
    llm = FakeLLM(call("schedule_task", kind="text", text="find evidence", when="+30"),
                  call("reflect", thought="要確認", message=""),
                  call("end_wake", checkpoint="checked A, next B", next_minutes=60, message=""))
    app = build_app(config, llm)
    await app.mind.reflect()
    store = app.assistant.s.mind
    task, = store.active_tasks()
    assert task.created_by == "angela"
    await app.mind.run_task(task)
    task = store.task(task.id)
    assert task.runs == 1 and task.next_run_at > clock.utcnow() + timedelta(minutes=59)
    assert "checked A" in await run(app.assistant, f"/work show {task.id}", "desktop")
    await run(app.assistant, f"/work pause {task.id}", "desktop")
    assert not store.active_tasks() and "paused" in await run(app.assistant, "/tasks", "desktop")
    await app.close()

    llm = FakeLLM(call("end_wake", checkpoint="finished", next_minutes=0, message="できたよ"))
    app = build_app(config, llm)
    store = app.assistant.s.mind
    inbox = Inbox()
    app.assistant.s.notifier.register_push("telegram", inbox)
    assert store.task(task.id).status == "paused"
    await run(app.assistant, f"/work resume {task.id}", "desktop")
    await app.mind.run_task(store.task(task.id))
    assert "checked A, next B" in llm.requests[0]["messages"][-1]["content"]
    assert [reply.text for reply in inbox.replies] == ["できたよ"]
    assert store.task(task.id).status == "completed" and store.task(task.id).runs == 2
    await app.close()


async def test_stop_thinking_keeps_progress_without_messages(config):
    app = build_app(config, FakeLLM())
    store = app.assistant.s.mind
    task = store.add_task("text", "follow up", clock.utcnow(), created_by="angela")
    await run(app.assistant, "/mind off", "desktop")
    await app.mind.step()
    assert not app.llm.requests and store.task(task.id).status == "pending"
    assert store.pause_task(task.id) and store.cancel_task(task.id)
    assert not store.resume_task(task.id)
    await app.close()


async def test_pause_live_task_preserves_tool_journal(config):
    llm = GatedLLM(call("note_add", text="done A", source="inferred"), respond("result"), gate=1)
    app = build_app(config, llm)
    store = app.assistant.s.mind
    task = store.add_task("research", "question", clock.utcnow())
    inbox = Inbox()
    app.assistant.s.notifier.register_push("telegram", inbox)
    job = asyncio.create_task(app.mind.run_task(task))
    await asyncio.wait_for(llm.waiting.wait(), 2)
    assert store.pause_task(task.id)
    await job
    assert not inbox.replies
    assert store.resume_task(task.id)
    await app.mind.run_task(store.task(task.id))
    assert len(app.assistant.s.notes.active()) == 1 and inbox.replies[0].text == "result"
    assert llm.requests[-1]["messages"][-1]["role"] == "tool"
    await app.close()


@pytest.mark.parametrize(("kind", "tool", "arg", "data"), [
    ("weather", "get_weather", "location", '{"place":"東京","now":{"weather":"sun","temperature_c":20},"days":[]}'),
    ("public_search", "web_search", "query", '[{"title":"東京","excerpt":"parks","url":"https://example.org"}]'),
])
async def test_fixed_jobs_use_exact_owner_input_and_retry_only_delivery(config, kind, tool, arg, data):
    app = build_app(config, FakeLLM())
    calls = []

    async def lookup(args, context):
        calls.append(args)
        return ToolResult(data)

    s = app.assistant.s
    s.tools.tools[tool] = Tool(tool, "", {}, lookup)
    task = {"kind": kind, "when": "+0", "text": "東京"}
    for context in (ToolContext("desktop", "大阪"), ToolContext("mind", "東京", background=True)):
        assert "error" in (await s.tools.call("schedule_task", task, context)).content
    await s.tools.call("schedule_task", task, ToolContext("desktop", "東京を調べて"))
    await app.mind.step()
    waiting, = s.mind.active_tasks()
    assert waiting.status == "waiting"
    inbox = Inbox()
    s.notifier.register_push("telegram", inbox)
    await app.mind.run_task(waiting)
    assert calls == [{arg: "東京"}] and not app.llm.requests
    assert "東京" in inbox.replies[0].text and "https://" in inbox.replies[0].text
    await app.close()


async def test_restart_after_sending_progress_resumes_without_sending_it_again(config, memory):
    first = call("send_message", text="調べているよ")
    llm = GatedLLM(first, gate=1)
    channel = RecordingChannel()
    app = build_app(config, llm, memory)
    job = asyncio.create_task(app.assistant.handle(Inbound(OWNER, "調査して", event_ids=("event",)), channel))
    await asyncio.wait_for(llm.waiting.wait(), 2)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    await app.close()

    app = build_app(config, FakeLLM(first, respond("結果")), memory)
    app.assistant.s.notifier.observe(channel)
    turn, = app.assistant.resumable_turns(clock.utcnow())
    assert await app.assistant.resume(turn)
    await app.assistant.handle(Inbound(OWNER, "調査して", event_ids=("event",)), channel)
    assert channel.sent == ["調べているよ", "結果"]
    await app.close()
    assert len(memory.ingested) == 1


async def test_stale_snapshot_and_internal_task_kinds_are_rejected(config):
    app = build_app(config, FakeLLM())
    s = app.assistant.s
    snapshot = s.mind.add_task("text", "open question", clock.utcnow())
    s.mind.move(snapshot.id, clock.utcnow() + timedelta(days=1))
    assert s.mind.start(snapshot, clock.utcnow()) is None
    bad = {"kind": "reflection", "text": "internal", "when": "+1"}
    reply = await s.tools.call("schedule_task", bad, ToolContext("desktop", "test"))
    assert "error" in reply.content
    for number in range(8):
        s.mind.add_task("text", str(number), clock.utcnow(), created_by="angela")
    with pytest.raises(ValueError, match="too many"):
        s.mind.add_task("text", "extra", clock.utcnow(), created_by="angela")
    assert not s.mind.resume_task(-1)
    await app.close()
