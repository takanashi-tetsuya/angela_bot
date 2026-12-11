from unittest.mock import AsyncMock, Mock
import asyncio
from types import SimpleNamespace

import pytest

pytest.importorskip("qqbot_agent_sdk")

from services.core.adapters.qq import QQAdapter, QQWebSocket
from services.core.chatbot.sensitive_topic_filter import SENSITIVE_TOPIC_REPLY


@pytest.fixture
def anyio_backend():
    return "asyncio"


def group_event(text, msg_id, group="group-A", **extra):
    return {"id": msg_id, "group_openid": group, "content": text,
            "author": {"member_openid": "reader"}, **extra}


@pytest.mark.anyio
async def test_full_group_messages_keep_mentions_and_own_reply_scope(monkeypatch):
    monkeypatch.setenv("QQ_GROUP_MODE", "mentions")
    api = SimpleNamespace(send_text=AsyncMock(return_value={"ext_info": {"ref_idx": "ref-A"}}))
    adapter = QQAdapter(api, SimpleNamespace(), app_id="app")
    submit = adapter.dispatcher.submit = Mock()
    async def receive(text, msg_id, **args):
        await adapter.on_message_event("GROUP_MESSAGE_CREATE", group_event(text, msg_id, **args))

    await receive("大家好", "1")
    await receive("小明你覺得呢", "2", mentions=[{"member_openid": "someone", "is_you": False}])
    submit.assert_not_called()
    await receive("大家準備好了嗎？", "3", mentions=[{"is_you": True}])
    submit.assert_called_once()
    await submit.call_args.kwargs["send_text"]("準備好了")
    assert api.send_text.await_args.kwargs["reply_to"] == "3"
    submit.reset_mock()
    reply = {"ext": ["ref_msg_idx=ref-A"]}
    await receive("能補充嗎？", "4", group="group-B", message_scene=reply)
    await receive("能補充嗎？", "5", message_scene={"ext": ["ref_msg_idx=other"]})
    submit.assert_not_called()
    await receive("能補充嗎？", "6", message_scene=reply)
    submit.assert_called_once()
    assert submit.call_args.kwargs["text"] == "能補充嗎？"


@pytest.mark.anyio
async def test_all_mode_drops_bots_and_missing_id_and_preserves_raw_text(monkeypatch):
    monkeypatch.setenv("QQ_GROUP_MODE", "all")
    adapter = QQAdapter(SimpleNamespace(), SimpleNamespace(), app_id="app")
    submit = adapter.dispatcher.submit = Mock()
    for kind in ("GROUP_MESSAGE_CREATE", "GROUP_AT_MESSAGE_CREATE"):
        await adapter.on_message_event(kind, group_event("我也是 bot", "bot", author={"member_openid": "b", "bot": True}))
    await adapter.on_message_event("GROUP_MESSAGE_CREATE", group_event("沒有訊息 ID", ""))
    await adapter.on_message_event("C2C_MESSAGE_CREATE", {"author": {"user_openid": "reader"}, "content": "無 ID"})
    submit.assert_not_called()
    await adapter.on_message_event("GROUP_MESSAGE_CREATE", group_event("@小明 這句是給你的", "plain"))
    submit.assert_called_once()
    assert submit.call_args.kwargs["text"] == "@小明 這句是給你的"


@pytest.mark.anyio
async def test_passive_sender_requires_message_id():
    api = SimpleNamespace(send_text=AsyncMock())
    adapter = QQAdapter(api, SimpleNamespace(), app_id="app")
    with pytest.raises(ValueError, match="incoming message ID"):
        await adapter._send_text(SimpleNamespace(message_id=""), "回覆")
    api.send_text.assert_not_awaited()


def test_real_gateway_dispatch_routes_and_deduplicates_without_network():
    received = []
    callbacks = SimpleNamespace(on_message_event=lambda kind, raw: (kind, raw["id"]))
    socket = QQWebSocket(callbacks=callbacks)
    socket._dispatch_to_main = received.append
    for kind in ("GROUP_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE", "GROUP_AT_MESSAGE_CREATE"):
        socket._handle_dispatch(kind, group_event("hello", "same-platform-event"))
    socket._handle_dispatch("GROUP_AT_MESSAGE_CREATE", group_event("direct", "another-event"))
    assert received == [("GROUP_MESSAGE_CREATE", "same-platform-event"), ("GROUP_AT_MESSAGE_CREATE", "another-event")]


@pytest.mark.anyio
@pytest.mark.parametrize("boundary", ["once", "expiry", "other_user", "other_group", "close", "other_mention", "other_quote",
                                     "full_mode_mention", "quote_me", "before_delivery", "failed", "notice"])
async def test_short_attention_through_dispatcher(monkeypatch, boundary):
    monkeypatch.setenv("QQ_GROUP_MODE", "attention")
    monkeypatch.setenv("BOT_DEBOUNCE_WAIT", "0")
    clock = [0]
    calls = []
    entered = asyncio.Event()
    release = asyncio.Event()

    async def process(message, delivery):
        calls.append(message.text)
        # A real runtime can send one paragraph before a downstream failure.
        await delivery.send_text(SENSITIVE_TOPIC_REPLY if boundary == "notice" else "第一段")
        if boundary == "before_delivery" and len(calls) == 1:
            entered.set()
            await release.wait()
        return boundary != "failed"

    runtime = SimpleNamespace(handle_message=process, event_deduplicator=Mock(), delivery_ledger=None)
    api = SimpleNamespace(send_text=AsyncMock(return_value={"ext_info": {"ref_idx": "bot-quote"}}))
    adapter = QQAdapter(api, runtime, app_id="app")
    adapter.group_attention.clock = lambda: clock[0]
    seq = 0

    async def message(text="然後呢？", *, kind="GROUP_MESSAGE_CREATE", author="reader", group="group-A", **extra):
        nonlocal seq
        seq += 1
        await adapter.on_message_event(kind, group_event(text, str(seq), group, author={"member_openid": author}, **extra))

    async def settle():
        if adapter.dispatcher._tasks:
            await asyncio.gather(*adapter.dispatcher._tasks.values())

    if boundary == "full_mode_mention":
        await message("開場", mentions=[{"is_you": True}])
    else:
        await message("開場", kind="GROUP_AT_MESSAGE_CREATE")
    if boundary == "before_delivery":
        await asyncio.wait_for(entered.wait(), 2)
        await message("晚安")
        release.set()
    await settle()
    assert calls == ["開場"]

    if boundary == "quote_me":
        await message("翻譯一下", message_scene={"ext": ["ref_msg_idx=bot-quote"]})
        await settle()
        assert calls == ["開場", "翻譯一下"]
    elif boundary == "other_user":
        await message(author="other")
    elif boundary == "other_group":
        await message(group="group-B")
        assert calls == ["開場"]
    elif boundary == "close":
        await message("晚安")
    elif boundary == "other_mention":
        await message(mentions=[{"member_openid": "other", "is_you": False}])
    elif boundary == "other_quote":
        await message(message_scene={"ext": ["ref_msg_idx=somebody-else"]})
    elif boundary == "expiry":
        clock[0] = 120

    await message()
    await settle()
    await message()
    await settle()
    accepted = boundary in {"once", "other_group", "quote_me", "full_mode_mention"}
    assert calls.count("然後呢？") == int(accepted)
    await adapter.close()
