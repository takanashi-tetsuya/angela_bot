"""QQ text delivery tests. The only transport here is an in-memory sink."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from services.core.chatbot.delivery import DeliveryLedger
from services.core.chatbot.event_dedup import EventClaim
from services.core.chatbot.runtime import AdapterRuntime
from services.core.chatbot.sensitive_topic_filter import SENSITIVE_TOPIC_REPLY
from services.core.chatbot.conversation import ConversationSessionBuffer
from packages.protocol.contracts.identity import PlatformIdentity


pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


QQ = PlatformIdentity("qq", "c2c:the-test-user", "測試")
ROOM = "c2c:demo:" + QQ.key
CLAIM = EventClaim("qq", "account", "event")
INDIRECT = "他們通常每五年舉辦一次。"


def runtime(reviewer, text=INDIRECT, ledger=None):
    sessions = ConversationSessionBuffer()
    result = SimpleNamespace(text=text, memory=SimpleNamespace(error=None), finalize=AsyncMock())
    coordinator = SimpleNamespace(sessions=sessions, handle=AsyncMock(return_value=result))
    return AdapterRuntime(memory=SimpleNamespace(), journal=None, ingestion_worker=None,
                          growth_worker=None, model_settings_store=None, coordinator=coordinator,
                          vision_engine=None, semaphore=asyncio.Semaphore(1), event_deduplicator=None,
                          delivery_ledger=ledger, qq_topic_reviewer=reviewer), result


def message(rt, send, text="多久辦一次？", **kwargs):
    return rt.process_message(identity=QQ, conversation_key=ROOM, text=text,
                              send_text=send, event_claims=[CLAIM], **kwargs)


@pytest.mark.parametrize("verdict", [True, False, "allow", TimeoutError()])
async def test_generated_text_requires_explicit_contextual_clearance(verdict):
    reviewer = SimpleNamespace(allows=AsyncMock())
    if isinstance(verdict, Exception):
        reviewer.allows.side_effect = verdict
    else:
        reviewer.allows.return_value = verdict
    rt, result = runtime(reviewer)
    rt.coordinator.sessions.add(ROOM, "user", "我們在聊一場會議。")
    rt.coordinator.sessions.add("telegram:the-test-user", "user", "無關會話")
    outgoing = AsyncMock()
    assert await message(rt, outgoing)
    reviewer.allows.assert_awaited_once_with(
        user_text="多久辦一次？", reply_text=INDIRECT,
        history=[{"role": "user", "content": "我們在聊一場會議。"}],
    )
    outgoing.assert_awaited_once_with(INDIRECT if verdict is True else SENSITIVE_TOPIC_REPLY)
    assert result.finalize.await_count == int(verdict is True)


async def test_missing_guard_and_unavailable_history_cannot_send_dynamic_command():
    send = AsyncMock()
    rt, _ = runtime(None)
    assert await message(rt, send, "/identity")
    send.assert_awaited_once_with(SENSITIVE_TOPIC_REPLY)
    rt.qq_topic_reviewer = SimpleNamespace(allows=AsyncMock(return_value=True))
    rt.coordinator.sessions = Mock()
    rt.coordinator.sessions.get.side_effect = OSError()
    send.reset_mock()
    assert await message(rt, send, "/identity")
    send.assert_awaited_once_with(SENSITIVE_TOPIC_REPLY)
    rt.qq_topic_reviewer.allows.assert_not_awaited()


async def test_clear_ack_survives_guard_outage_and_clears_context():
    rt, _ = runtime(None)
    rt.coordinator.clear_recent_context = Mock(return_value=3)
    send = AsyncMock()
    assert await message(rt, send, "/clear")
    send.assert_awaited_once_with("已清空這段對話的 3 則近期訊息。長期記憶仍保留。")
    rt.coordinator.clear_recent_context.assert_called_once_with(QQ, conversation_key=ROOM)


async def test_qq_group_attention_followup_passes_the_same_contextual_guard(monkeypatch):
    pytest.importorskip("qqbot_agent_sdk")
    from services.core.adapters.qq import QQAdapter
    monkeypatch.setenv("QQ_GROUP_MODE", "attention")
    monkeypatch.setenv("BOT_DEBOUNCE_WAIT", "0")
    review = SimpleNamespace(allows=AsyncMock(side_effect=[True, False]))
    rt, _ = runtime(review, text="可以先試試這個方法。")
    rt.event_deduplicator = Mock()
    sink = SimpleNamespace(send_text=AsyncMock(return_value={"id": "simulated"}))
    adapter = QQAdapter(sink, rt, app_id="local-fixture")
    room = "group:classroom:qq:group:reader"
    rt.coordinator.sessions.add(room, "user", "我們在練習。")
    for i, (kind, text) in enumerate((
        ("GROUP_AT_MESSAGE_CREATE", "可以教我嗎？"),
        ("GROUP_MESSAGE_CREATE", "然後呢？"),
        ("GROUP_MESSAGE_CREATE", "然後呢？"),
    )):
        await adapter.on_message_event(kind, {"id": str(i), "group_openid": "classroom",
                                             "author": {"member_openid": "reader"}, "content": text})
        await asyncio.gather(*adapter.dispatcher._tasks.values())
    assert [call.args[2] for call in sink.send_text.await_args_list] == ["可以先試試這個方法。", SENSITIVE_TOPIC_REPLY]
    assert review.allows.await_count == 2
    assert review.allows.await_args.kwargs["user_text"] == "然後呢？"
    assert review.allows.await_args.kwargs["history"] == [{"role": "user", "content": "我們在練習。"}]
    await adapter.close()


async def test_telegram_uses_its_own_delivery_path_without_classification():
    review = SimpleNamespace(allows=AsyncMock(return_value=False))
    text = "這是在談中國共產黨的歷史。"
    rt, result = runtime(review, text)
    send = AsyncMock()
    assert await rt.process_message(identity=PlatformIdentity("telegram", "the-test-user"),
                                    text="談談黨史。", send_text=send)
    send.assert_awaited_once_with(text)
    result.finalize.assert_awaited_once()
    review.allows.assert_not_awaited()


@pytest.mark.parametrize("tamper", [None, "reply", "source", "legacy"])
async def test_restart_checks_exact_approved_prepared_reply_without_fresh_history(tmp_path, tamper):
    # Interrupt right after prepare and before the transport transition.
    path = tmp_path / "outbox.sqlite"
    ledger = DeliveryLedger(path)
    review = SimpleNamespace(allows=AsyncMock(return_value=True))
    rt, result = runtime(review, ledger=ledger)
    original_transition = ledger.transition
    def crash(*args):
        if args[1] == "prepared":
            raise asyncio.CancelledError
        return original_transition(*args)
    ledger.transition = crash
    send = AsyncMock()
    try:
        with pytest.raises(asyncio.CancelledError):
            await message(rt, send)
        review.allows.assert_awaited_once()
        send.assert_not_awaited()
        row = ledger.find([CLAIM])
        assert row["state"] == "prepared"
        p = json.loads(row["payload"])
        if tamper == "reply":
            p["reply_text"] += "另外還有……"
        if tamper == "source":
            p["user_text"] = "換個歷史話題"
        if tamper == "legacy":
            del p["qq_topic_approval"]
        if tamper:
            ledger.replace_prepared_payload(row["id"], p)
    finally:
        ledger.close()
    ledger = DeliveryLedger(path)
    try:
        rt, _ = runtime(None, ledger=ledger)
        assert await message(rt, send)
        assert await message(rt, send)
        send.assert_awaited_once_with(SENSITIVE_TOPIC_REPLY if tamper else INDIRECT)
        row = ledger.find([CLAIM])
        assert row["state"] == "committed"
        assert json.loads(row["payload"])["commit"] is (tamper is None)
        assert bool(rt.coordinator.sessions.get(ROOM)) is (tamper is None)
        rt.coordinator.handle.assert_not_awaited()
    finally:
        ledger.close()


async def test_cancelled_review_does_not_send_or_commit():
    rt, result = runtime(SimpleNamespace(allows=AsyncMock(side_effect=asyncio.CancelledError)))
    send = AsyncMock()
    with pytest.raises(asyncio.CancelledError):
        await message(rt, send)
    send.assert_not_awaited()
    result.finalize.assert_not_awaited()
