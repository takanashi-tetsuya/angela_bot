from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest

from services.core.adapters import telegram as tg
from services.core.chatbot.initiative import Checkins, GroupAttention, PrivateRoom
from services.core.chatbot.conversation import ConversationSessionBuffer

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Clock:
    def __init__(self):
        self.now = datetime(2026, 11, 20, 9, tzinfo=ZoneInfo("Asia/Tokyo")).timestamp()

    def __call__(self):
        return self.now


@pytest.fixture
def fixture(tmp_path):
    clock = Clock()
    store = Checkins(tmp_path / "bot.sqlite", clock=clock)
    room = PrivateRoom(99, 4, 15)
    options = dict(can_send=lambda room: True, busy=lambda room: False,
                   draft=AsyncMock(return_value="老師，拼圖完成了嗎？"), send=AsyncMock())
    yield clock, store, room, options
    store.close()


async def test_explicit_survives_restart_respects_account_scope_and_dedup(tmp_path):
    clock = Clock()
    path = tmp_path / "appointments.sqlite"
    store = Checkins(path, clock=clock)
    room = PrivateRoom(9, 7, 3)
    reply = store.command(room, ["1", "海報"], event="one")
    clock.now += 40
    assert store.command(room, ["1", "海報"], event="one") == reply
    store.close()
    clock.now += 20
    store = Checkins(path, clock=clock)
    dispatch = dict(can_send=lambda _: True, busy=lambda _: False, draft=AsyncMock(), send=AsyncMock())
    try:
        await store.dispatch_due(10, **dispatch)
        dispatch["send"].assert_not_called()
        await store.dispatch_due(9, **dispatch)
        await store.dispatch_due(9, **dispatch)
        dispatch["send"].assert_awaited_once_with(room, "之前約好聊的「海報」，現在進展怎麼樣？")
        dispatch["draft"].assert_not_called()
    finally:
        store.close()


async def test_idle_requires_opt_in_completed_turn_and_new_activity(fixture):
    clock, store, room, options = fixture
    store.conversation_finished(room, "未授權的資料")
    clock.now += 4*3600
    await store.dispatch_due(room.bot_id, **options)
    options["draft"].assert_not_called()
    store.command(room, ["on"], event="01")
    store.conversation_finished(room, "我明天要拼好拼圖")
    clock.now += 4*3600
    await store.dispatch_due(room.bot_id, **options)
    options["draft"].assert_awaited_once_with("我明天要拼好拼圖")
    options["send"].assert_awaited_once_with(room, "老師，拼圖完成了嗎？")
    store.conversation_finished(room, "我還差三片")
    clock.now += 4*3600
    await store.dispatch_due(room.bot_id, **options)
    assert options["send"].await_count == 1
    clock.now += 20*3600
    await store.dispatch_due(room.bot_id, **options)
    await store.dispatch_due(room.bot_id, **options)
    assert options["send"].await_count == 2


async def test_sleep_cancel_and_incoming_comment_invalidate_pending_draft(fixture):
    clock, store, room, options = fixture
    store.command(room, ["on"], event="on")
    store.conversation_finished(room, "我的海報還沒完成")
    clock.now += 4*3600
    async def interrupt(_):
        store.conversation_started(room)
        return "海報現在怎麼樣？"
    options["draft"] = interrupt
    await store.dispatch_due(room.bot_id, **options)
    options["send"].assert_not_called()
    clock.now += 8*3600 + 59*60
    ack = store.command(room, ["2", "樣稿"], event="appt")
    assert "11/21 08:00" in ack
    clock.now += 2*60
    await store.dispatch_due(room.bot_id, **options)
    options["send"].assert_not_called()
    store.command(room, ["off"], event="off")
    clock.now += 11*3600
    await store.dispatch_due(room.bot_id, **options)
    options["send"].assert_not_called()


async def test_cancel_during_turn_then_reenroll_does_not_reuse_prior_cue(fixture):
    clock, store, room, options = fixture
    assert store.conversation_started(room) is None
    store.command(room, ["on"], event="consent1")
    version = store.conversation_started(room)
    store.command(room, ["off"], event="reset")
    store.command(room, ["on"], event="consent2")
    store.conversation_finished(room, "較早授權範圍的話題", "嗯。", started_version=version)
    clock.now += 4*3600
    await store.dispatch_due(room.bot_id, **options)
    options["draft"].assert_not_called()


@pytest.mark.parametrize("scenario", ["expired", "permission", "ambiguous"])
async def test_no_late_or_unauthorized_or_duplicate_sends(fixture, scenario):
    clock, store, room, options = fixture
    store.command(room, ["1"], event="register")
    clock.now += 61
    if scenario == "expired":
        clock.now += 7200
    if scenario == "permission":
        options["can_send"] = lambda _: False
    if scenario == "ambiguous":
        options["send"].side_effect = OSError()
    for _ in range(2):
        await store.dispatch_due(room.bot_id, **options)
    assert options["send"].await_count == int(scenario == "ambiguous")


def test_group_focus_scoped_to_room_user_topic_and_one_actual_followup():
    clock = Clock()
    att = GroupAttention(clock)
    room = (-9, 3)
    att.answered(room, 6)
    assert not att.followup((-9, 4), 6, "可以再解釋嗎？")
    assert not att.followup(room, 99, "可以再解釋嗎？")
    assert att.followup(room, 6, "可以再解釋嗎？")
    assert not att.followup(room, 6, "可以再解釋嗎？")
    att.answered(room, 6)
    assert not att.followup(room, 6, "今天中午要吃什麼？", consume=False)
    assert not att.followup(room, 6, "那你呢？")
    att.answered(room, 6)
    assert att.followup(room, 6, "那下一階段的用量呢？")
    att.answered(room, 6)
    assert not att.followup(room, 6, "那就結束吧，晚安。")
    assert not att.followup(room, 6, "那第二輪呢？")
    att.answered(room, 6)
    clock.now += 121
    assert not att.followup(room, 6, "還有呢？")


def test_group_attention_telegram_routing_isolates_memory(monkeypatch):
    monkeypatch.setenv("TELEGRAM_GROUP_MODE", "attention")
    attention = GroupAttention()
    room = (-9, 3)
    msg = SimpleNamespace(text="", caption=None, message_thread_id=3, reply_to_message=None)
    user = SimpleNamespace(id=6, username="alice", full_name="Alice")
    update = SimpleNamespace(effective_message=msg, effective_user=user,
                             effective_chat=SimpleNamespace(type="supergroup", id=-9))
    context = SimpleNamespace(bot=SimpleNamespace(username="AronaBot", id=99),
                              application=SimpleNamespace(bot_data={"group_attention": attention}))
    assert tg.telegram_identity(update).platform_user_id == "group:-9:3:6"
    msg.text = "@AronaBot 求一個說明"
    assert tg._telegram_group_allowed(update, context)
    msg.text = "@AronaBotExtra 嗨"
    assert not tg._telegram_group_allowed(update, context)
    msg.text = "/start@OtherBot"
    assert not tg._telegram_group_allowed(update, context)
    msg.text = "還有呢？"
    attention.answered(room, 6)
    msg.reply_to_message = SimpleNamespace(from_user=SimpleNamespace(id=3))
    assert not tg._telegram_group_allowed(update, context)
    msg.reply_to_message = None
    assert not tg._telegram_group_allowed(update, context)
    msg.reply_to_message = SimpleNamespace(from_user=SimpleNamespace(id=99))
    assert tg._telegram_group_allowed(update, context)


async def test_private_commands_and_scheduler_use_actual_telegram_entrypoints(tmp_path, monkeypatch):
    clock = Clock()
    store = Checkins(tmp_path / "telegram.sqlite", clock=clock)
    bot = SimpleNamespace(id=77, username="fixture_bot", send_message=AsyncMock(
        return_value=SimpleNamespace(message_id=454)))
    message = SimpleNamespace(text="/checkin 1 拼圖", message_thread_id=5)
    update = SimpleNamespace(effective_message=message, effective_chat=SimpleNamespace(id=2, type="private"),
                             effective_user=SimpleNamespace(id=2, username="owner"), update_id=101)
    sessions = ConversationSessionBuffer()
    runtime = SimpleNamespace(event_deduplicator=Mock(), command_reply=AsyncMock(),
                              coordinator=SimpleNamespace(sessions=sessions))
    app = SimpleNamespace(bot=bot, bot_data={"checkins": store, "adapter_runtime": runtime})
    context = SimpleNamespace(bot=bot, application=app)
    monkeypatch.delenv("TELEGRAM_TEST_INVITE", raising=False)
    monkeypatch.delenv("TELEGRAM_WHITELIST_ENABLED", raising=False)
    try:
        await tg.handle_command(update, context)
        assert "09:01" in bot.send_message.await_args.kwargs["text"]
        runtime.command_reply.assert_not_called()
        clock.now += 60
        # Stop the real polling loop immediately after its first tick.
        import asyncio
        task = asyncio.create_task(tg._checkin_loop(app, runtime, store))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert bot.send_message.await_count == 2
        assert bot.send_message.await_args.kwargs == dict(chat_id=2, message_thread_id=5,
            text="之前約好聊的「拼圖」，現在進展怎麼樣？")
        turns = sessions.get("telegram:2:5:2")
        assert [(t.role, t.content) for t in turns] == [("assistant", bot.send_message.await_args.kwargs["text"])]
    finally:
        store.close()


@pytest.mark.parametrize("decision,terminal,expected", [
    ('{"action":"ask","text":"老師，海報後來畫好了嗎？"}', "stop", "老師，海報後來畫好了嗎？"),
    ('{"action":"skip","text":""}', "stop", ""),
    ('{"action":"ask","text":"SKIP。"}', "stop", ""),
    ('{"action":"ask","text":"不完整"}', "length", ""),
    ('{"action":"ask","text":"A","text":"B"}', "stop", ""),
    ('[["action","ask"],["text","A"]]', "stop", ""),
    ('garbage', "stop", ""),
])
async def test_draft_only_dispatches_a_complete_opted_question(decision, terminal, expected):
    import asyncio
    from services.core.chatbot.llm.engine import GenerationText
    model = SimpleNamespace(generate_response=AsyncMock(return_value=GenerationText(
        decision, finish_reason=terminal, model="fixture")))
    runtime = SimpleNamespace(semaphore=asyncio.Semaphore(1), coordinator=SimpleNamespace(
        persona_prompt_factory=lambda: "阿洛娜", fast_chat_engine=model))
    assert await tg.draft_checkin(runtime, "海報還沒完成") == expected
    assert model.generate_response.await_count == 1


async def test_auto_draft_rechecks_permission_and_does_not_use_long_or_stop_cues(fixture):
    clock, store, room, options = fixture
    store.command(room, ["on"], event="enroll")
    for text in ("不用提醒我", "x" * 1601):
        store.conversation_started(room)
        store.conversation_finished(room, text, "好的。")
        clock.now += 4*3600
        await store.dispatch_due(room.bot_id, **options)
    options["draft"].assert_not_called()
    store.conversation_started(room)
    store.conversation_finished(room, "我在想模型的配色。", "幫你留意！")
    before = iter([True, False])
    options["can_send"] = lambda _: next(before)
    clock.now += 4*3600
    await store.dispatch_due(room.bot_id, **options)
    import json
    assert json.loads(options["draft"].await_args.args[0]) == {
        "user": "我在想模型的配色。", "assistant": "幫你留意！"}
    options["send"].assert_not_called()
