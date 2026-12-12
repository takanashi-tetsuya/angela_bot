from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from angela.conversation import commands
from angela.conversation.agent import RESPOND
from angela.conversation.events import Journal
from angela.domain import Emotion, Identity, Inbound
from angela.infra import clock
from angela.llm import LLMError
from angela.llm.tokens import estimate_text
from angela.mind.psychology import KEY, PROMPT_BUDGET, State

from .conftest import FakeLLM, RecordingChannel, call, make_config, respond
from .helpers import build_app, live_context

NOW = datetime(2026, 12, 11, 14, 59, tzinfo=UTC)  # 23:59 in Tokyo
OWNER = Identity("telegram", "42")


async def say(app, text, *, owner=OWNER, events=()):
    channel = RecordingChannel(owner.platform)
    await app.assistant.handle(Inbound(owner, text, event_ids=events), channel)
    return channel


def properties(request):
    return request["tools"][-1]["function"]["parameters"]["properties"]


def test_moods_fade_independently_and_do_not_grow_from_clock_skew():
    state = State(updated=NOW)
    for mood in ("joy", "fatigue", "curiosity", "concern"):
        for _ in range(5):
            state.react(mood)
    assert set(state.mood.values()) == {1.0}
    state.advance(NOW - timedelta(hours=1))
    assert state.updated == NOW
    state.advance(NOW + timedelta(hours=2))
    assert state.mood["fatigue"] == 0.25 and state.mood["joy"] == 0.5
    assert state.mood["curiosity"] > state.mood["concern"] > state.mood["joy"]
    state.react("relief")
    assert "concern" not in state.mood
    state.advance(NOW + timedelta(days=1))
    assert not state.mood
    for _ in range(10):
        state.react(None, Emotion.HAPPY)
    assert 0 < state.mood["joy"] < 0.45


async def test_continuity_across_platforms_restart_and_local_midnight(config, memory, monkeypatch):
    monkeypatch.setattr(clock, "utcnow", lambda: NOW)
    llm = FakeLLM(call("respond", text="わかったわ。", emotion="soft", feeling="curiosity",
                       habit="先に結論を話して", shared="一緒に最初の本を完成させた"),
                  respond("ええ。", "neutral"))
    app = build_app(config, llm, memory)
    persona = app.assistant.s.persona.render()
    message = "一緒に最初の本を完成させたね。これからも先に結論を話して。"
    channel = await say(app, message, events=("event1",))
    await say(app, message, events=("event1",))
    assert channel.sent == ["わかったわ。"] and channel.presented[0].emotion == Emotion.SOFT
    await say(app, "続けて", owner=Identity("desktop", "owner"))
    assert len(llm.requests) == 2
    assert "habit" in properties(llm.requests[0]) and "Your mood" not in live_context(llm.requests[0])
    live = live_context(llm.requests[1])
    assert persona in llm.requests[1]["messages"][0]["content"]
    assert "curiosity" in live and "先に結論を話して" in live
    assert "一緒に最初の本を完成させた" in live
    assert app.assistant.s.psychology.state(NOW).chat_days == 1
    assert "結論" not in app.assistant.s.mind.setting(KEY)
    await app.close()
    assert memory.ingested == [[{"role": "user", "content": text} for text in (message, "続けて")]]

    later = NOW + timedelta(days=3)
    monkeypatch.setattr(clock, "utcnow", lambda: later)
    app = build_app(config, FakeLLM(respond("了解", "neutral")), memory)
    state = app.assistant.s.psychology.state(later)
    assert state.mood == {} and state.habit.message_id == state.shared.message_id == 1
    await say(app, "久しぶり")
    assert app.assistant.s.psychology.state(later).chat_days == 2
    assert "先に結論を話して" in live_context(app.llm.requests[0])
    await app.close()


async def test_only_verbatim_owner_quotes_can_update_relationship(config, monkeypatch):
    monkeypatch.setattr(clock, "utcnow", lambda: NOW)
    llm = FakeLLM(call("respond", text="了解", emotion="neutral", habit="短く答えて", shared="作り話"),
                  call("respond", text="了解", emotion="neutral", habit={"bad": "type"}, feeling=["bad"], shared="了解"),
                  call("respond", text="了解", emotion="neutral", habit="詳しく話して"),
                  respond("回答", "neutral"))
    app = build_app(config, llm)
    s = app.assistant.s
    await say(app, "これからは短く答えて")
    await say(app, "次の件")
    first = s.psychology.state(NOW)
    assert first.habit.message_id == 1 and first.shared is None and not first.mood
    monkeypatch.setattr(clock, "utcnow", lambda: NOW + timedelta(minutes=2))
    await say(app, "今後は詳しく話して")
    assert s.psychology.state(clock.utcnow()).chat_days == 2
    status = await commands.run(app.assistant, "/mind status", "telegram")
    assert "詳しく話して" in status and "短く答えて" not in status and "#5" in status
    await say(app, "不要查記憶，直接回答")
    assert "詳しく話して" not in live_context(llm.requests[-1])
    assert len(llm.requests) == 4
    await app.close()


async def test_reflection_and_revisit_can_change_mood_without_creating_owner_facts(config, memory):
    llm = FakeLLM(call("reflect", thought="調べよう", message="", feeling="concern", habit="invented"),
                  call("end_wake", checkpoint="確認した", message="", next_minutes=0, feeling="relief"))
    app = build_app(config, llm, memory)
    s = app.assistant.s
    task = s.mind.add_task("text", "本の出典", clock.utcnow(), created_by="angela")
    await app.mind.reflect()
    assert "feeling" in properties(llm.requests[0]) and "habit" not in properties(llm.requests[0])
    assert "本の出典" in live_context(llm.requests[0])
    await app.mind.step()
    assert "concern" in live_context(llm.requests[1])
    state = s.psychology.state(clock.utcnow())
    assert not state.mood and not state.chat_days and not state.habit
    assert s.mind.task(task.id).status == "completed" and len(llm.requests) == 2
    assert not s.history.recent(10) and not s.writer.pending_count()
    await app.close()


async def test_active_intentions_show_bounded_progress_and_reset_leaves_tasks_alone(config):
    app = build_app(config, FakeLLM(respond("了解"), respond("うん"), respond("はい")))
    s = app.assistant.s
    task = s.mind.add_task("text", "topic", NOW, created_by="angela")
    s.mind.complete(s.mind.start(task, NOW), "saved", NOW, checkpoint="abcd" * 150, revisit=NOW + timedelta(hours=1))
    await say(app, "first")
    live = live_context(app.llm.requests[0])
    assert "topic" in live and "abcd" in live and "abcd" * 30 not in live
    await say(app, "/mind reset")
    assert s.psychology.prompt(clock.utcnow()) == "" and s.mind.task(task.id).checkpoint
    assert s.mind.pause_task(task.id)
    await say(app, "next")
    assert "topic" not in live_context(app.llm.requests[1])
    assert s.mind.cancel_task(task.id)
    await say(app, "again")
    assert "topic" not in live_context(app.llm.requests[2])
    await app.close()


async def test_errors_held_replies_and_failed_delivery_never_change_state(config):
    llm = FakeLLM(LLMError("down"), respond("held"), {"decision": "uncertain"}, respond("lost"))
    app = build_app(config, llm)
    await say(app, "hi")
    await say(app, "hi", owner=Identity("qq", "c2c:owner"))
    channel = RecordingChannel()
    channel.send = AsyncMock(side_effect=ConnectionError)
    with pytest.raises(ConnectionError):
        await app.assistant.handle(Inbound(OWNER, "hello"), channel)
    assert not app.assistant.s.mind.setting(KEY)
    await app.close()


async def test_saved_response_updates_once_on_successful_resume(config):
    app = build_app(config, FakeLLM())
    s = app.assistant.s
    turn = s.events.start("owner", "telegram", {"text": "短く答えて"})
    s.history.append("user", "短く答えて", "telegram", turn_id=turn.id)
    Journal(s.events, turn.id).final({"text": "ええ", "habit": "短く答えて", "feeling": "joy"})
    inbox = AsyncMock(side_effect=[ConnectionError, None])
    s.notifier.register_push("telegram", inbox)
    assert not await app.assistant.resume(turn)
    assert not s.mind.setting(KEY)
    assert await app.assistant.resume(turn)
    saved = s.mind.setting(KEY)
    assert saved and await app.assistant.resume(turn)
    assert saved == s.mind.setting(KEY) and not app.llm.requests and inbox.await_count == 2
    await app.close()


async def test_bounded_prompt_and_no_schema_leaks_when_disabled(tmp_path):
    config = make_config(tmp_path)
    quote = "語" * 48
    llm = FakeLLM(call("respond", text="了解", emotion="neutral", habit=quote, shared=quote))
    app = build_app(config, llm)
    await say(app, quote)
    s = app.assistant.s
    assert estimate_text(s.psychology.prompt(clock.utcnow())) <= PROMPT_BUDGET
    assert "habit" not in RESPOND.schema["function"]["parameters"]["properties"]
    saved = s.mind.setting(KEY)
    await app.close()

    app = build_app(make_config(tmp_path, mind={"psychology": False}), FakeLLM(respond("了解")))
    await say(app, "again")
    assert "feeling" not in properties(app.llm.requests[0])
    assert quote not in live_context(app.llm.requests[0])
    assert app.assistant.s.mind.setting(KEY) == saved
    await app.close()


async def test_one_day_for_multiple_progress_messages_and_no_change_for_silence(config):
    llm = FakeLLM(call("end_turn"), call("send_message", text="報告"), call("end_turn"))
    app = build_app(config, llm)
    s = app.assistant.s
    await say(app, "no reply needed")
    assert not s.mind.setting(KEY)
    await say(app, "report only")
    assert s.psychology.state(clock.utcnow()).chat_days == 1
    await app.close()


async def test_intentions_are_bounded_and_current_work_is_not_duplicated(config):
    app = build_app(config, FakeLLM(call("end_wake", checkpoint="完了", message="", next_minutes=0)))
    s = app.assistant.s
    tasks = [s.mind.add_task("text", f"topic_{i}", NOW + timedelta(hours=i), created_by="angela") for i in range(4)]
    await app.mind.run_task(tasks[0])
    live = live_context(app.llm.requests[0])
    assert "topic_1" in live and "topic_2" in live
    assert "topic_0" not in live and "topic_3" not in live
    assert "topic_0" in app.llm.requests[0]["messages"][-1]["content"]
    assert len(s.mind.active_tasks()) == 3
    await app.close()


async def test_invalid_state_or_missing_sources_cannot_break_chat(config):
    app = build_app(config, FakeLLM(call("respond", text="了解", emotion="neutral", habit="短く")))
    s = app.assistant.s
    s.mind.set_setting(KEY, "{")
    assert s.psychology.prompt(clock.utcnow()) == ""
    await say(app, "短く")
    assert "短く" in s.psychology.prompt(clock.utcnow())
    app.db.execute("DELETE FROM messages WHERE role = 'user'")
    assert "短く" not in s.psychology.prompt(clock.utcnow())
    await app.close()


async def test_small_model_can_omit_fields_and_never_run_a_text_command(config):
    from angela.llm import Completion

    app = build_app(config, FakeLLM(Completion('respond "わかったわ。" neutral\n\n（注：説明）'),
                                     call("respond", text="やったね！", emotion="happy", shared="アプリを一緒に作った"),
                                     Completion('cancel_task {"id":1}')))
    first = await say(app, "これからは結論を先に短く話してほしい。")
    assert first.sent == ["わかったわ。"]
    await say(app, "やったね、一緒に初めてのアプリを完成させたね！")
    s = app.assistant.s
    state = s.psychology.state(clock.utcnow())
    assert state.habit.message_id == 1 and state.shared.message_id == 3
    assert "joy" in state.mood
    task = s.mind.add_task("reminder", "test", NOW)
    await say(app, "test")
    assert s.mind.task(task.id).status == "pending"
    assert len(app.llm.requests) == 3
    await app.close()


@pytest.mark.parametrize("message", [
    "一緒に初めてのアプリを完成させたね？", "もし一緒に本を作ったら", "如果我們一起完成了這個項目",
    "We finished a project together?", "以後請先說結論嗎？", "What if we completed a book together",
])
async def test_questions_and_hypotheticals_are_not_relationship_evidence(config, message):
    llm = FakeLLM(call("respond", text="考えてみるね", emotion="neutral", habit=message, shared=message))
    app = build_app(config, llm)
    await say(app, message)
    state = app.assistant.s.psychology.state(clock.utcnow())
    assert state.habit is None and state.shared is None
    await app.close()


@pytest.mark.parametrize(("habit", "milestone"), [
    ("以後請簡短回答。", "我們一起完成了第一份報告！"),
    ("From now on, keep your answers concise.", "We completed the book together."),
])
async def test_explicit_short_statements_need_no_extra_extraction_call(config, habit, milestone):
    app = build_app(config, FakeLLM(respond("はい"), respond("やったね")))
    s = app.assistant.s
    await say(app, habit)
    await say(app, milestone)
    state = s.psychology.state(clock.utcnow())
    assert state.habit.read(s.history) == habit and state.shared.read(s.history) == milestone
    assert len(app.llm.requests) == 2
    await app.close()
