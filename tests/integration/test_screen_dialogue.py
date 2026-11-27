import asyncio
import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from services.core.adapters.desktop import DesktopChat
from services.core.agent import DesktopSession
from services.core.chatbot.conversation import ConversationSessionBuffer
from services.core.event_bus import EventBus
from services.core.screen_dialogue import asks_to_inspect, inspect_activity
from services.perception.inspection import InspectionResult, ObservedRegion
from services.voice import desktop_audio
from tests.integration.test_emotional_voice import _wav


@pytest.mark.parametrize("text", [
    "你看看我正在做什麼", "看看我桌面", "請幫我看一下我的螢幕。", "你能看出来我在干嘛吗？",
    "你看看，我在干啥？", "你能看見我的畫面嗎？", "麻煩你看下桌面。",
    "Angela，看一眼我的桌面，告訴我現在在做什麼", "我的屏幕上有什么？",
    "いま何してる？", "私が今何をしているか分かる？", "今の画面を見てくれる？",
    "ねえ、私の画面に何が映ってる？", "画面を見て、私が今何してるかわかる？",
])
def test_direct_current_inspection_requests(text):
    assert asks_to_inspect(text)


@pytest.mark.parametrize("text", [
    "怎樣讓你看我的螢幕？", "如果問你「看看我桌面」會怎樣？", "截圖要怎麼做？", "你正在做什麼？",
    "我剛才在做什麼？", "看看我的代碼", "桌面上怎么设置输入法？", "如果我在做什麼你會告訴我嗎",
    'print("いま何してる？")', "「画面を見て」ってどういう意味？", "画面を見てほしい時はどうすればいい？",
    "きみは今何してる？", "いま何してるか聞かれたら？", "このコードを見て。", "教我怎麼截圖\n看看我桌面",
])
def test_other_chat_does_not_capture(text):
    assert not asks_to_inspect(text)


@pytest.mark.parametrize(("state", "message"), [
    ("unconfirmed", "はっきり分からなかった"), ("sensitive", "プライバシー"),
    ("unavailable", "読み取れなかった"), ("not_shared", "共有する範囲"),
])
def test_inspection_failure_reports_reason_locally(state, message):
    result = InspectionResult(state, (ObservedRegion("code_editor", "syntax", .95),))
    screen = SimpleNamespace(inspect_now=AsyncMock(return_value=result))
    reply = asyncio.run(inspect_activity(SimpleNamespace(screen=screen)))
    assert message in reply and "コード" not in reply
    screen.inspect_now.assert_awaited_once()


@pytest.mark.parametrize("voice_turn", [False, True])
def test_screen_reply_uses_normal_voice_but_never_enters_chat_model_history(monkeypatch, voice_turn):
    async def run():
        bus = EventBus()
        sessions = ConversationSessionBuffer()
        runtime = SimpleNamespace(coordinator=SimpleNamespace(sessions=sessions), process_message=AsyncMock(return_value=True))
        factory = AsyncMock(return_value=runtime)
        session = DesktopSession(DesktopChat(factory), Mock(), bus)
        session.tasks.call = AsyncMock()
        inspect = AsyncMock(return_value=InspectionResult("confirmed", (
            ObservedRegion("code_editor", "syntax", .98), ObservedRegion("chart", "bars", .94),
            ObservedRegion("private OCR must never escape", "arbitrary description", .8))))
        session.autonomy = SimpleNamespace(screen=SimpleNamespace(state="active", inspect_now=inspect),
            exploration=Mock(), user_interaction=AsyncMock(), last_spontaneous_speech=None, close=AsyncMock())
        events = []

        async def receive(event):
            kind, data = event["type"], event["payload"]
            events.append(event)
            if kind == "voice.playback.chunk":
                end = data["offset"] + len(base64.b64decode(data["data"]))
                await session.voice.handle("voice.playback.ack", {"epoch":1, "offset":end})

        bus.subscribe(receive)
        monkeypatch.setenv("ANGELA_TTS_BACKEND", "system")
        synth = AsyncMock(return_value=_wav(16000, b"\x00\x04" * 320))
        monkeypatch.setattr(desktop_audio, "synthesize_segment", synth)
        await session.voice.handle("voice.configure", {"epoch":1, "enabled":True})
        try:
            request = "你看看我正在做什麼"
            if voice_turn:
                # DesktopVoice passes a finalized ASR utterance to this same callback.
                await session.voice.submit_text(request)
            else:
                await session.handle({"type":"chat.send", "payload":{"text":request}})
            await session.turn
            await asyncio.wait_for(session.voice._job, 2)
            inspect.assert_awaited_once()
            factory.assert_not_awaited()
            reply, = [e["payload"]["text"] for e in events if e["type"] == "chat.reply"]
            assert "コードエディター" in reply and "棒グラフ" in reply and "分からない" in reply
            assert "書いて" not in reply and "private" not in reply
            assert "".join(call.args[0] for call in synth.await_args_list) == reply
            assert all(call.kwargs["japanese"] for call in synth.await_args_list)
            assert "".join(e["payload"]["performance"]["text"] for e in events
                           if e["type"] == "voice.playback.begin") == reply
            await session.handle({"type":"chat.send", "payload":{"text":"スクリーンショットの撮り方を教えて。"}})
            await session.turn
            assert runtime.process_message.await_args.kwargs["text"] == "スクリーンショットの撮り方を教えて。"
            assert not sessions.get("desktop:local:session:default")
            inspect.assert_awaited_once()
        finally:
            await session.close()
    asyncio.run(run())


def test_chat_waits_for_a_new_observation_and_can_cancel_mid_inspection():
    from tests.perception.test_screen_inspection import CHART, EDITOR, FRAME, source

    async def run():
        async with source([[CHART], [EDITOR]]) as (screen, frames, vision):
            await frames.put(FRAME.copy())
            async with asyncio.timeout(2):
                while not screen.on_observation.call_count:
                    await asyncio.sleep(.002)
            assert next(iter(screen.exploration.world.objects.values())).kind == "chart"
            bus, replies = EventBus(), []
            async def receive(event):
                if event["type"] == "chat.reply":
                    replies.append(event["payload"]["text"])
            bus.subscribe(receive)
            factory = AsyncMock(side_effect=AssertionError("unexpected cloud route"))
            session = DesktopSession(DesktopChat(factory), Mock(), bus)
            session.tasks.call = AsyncMock()
            session.autonomy = SimpleNamespace(screen=screen, exploration=screen.exploration,
                user_interaction=AsyncMock(), close=AsyncMock())
            try:
                async def request():
                    await session.handle({"type":"chat.send", "payload":{"text":"看看我桌面"}})
                    async with asyncio.timeout(2):
                        while not screen.inspection_pending:
                            await asyncio.sleep(0)
                await request()
                await frames.put(FRAME.copy())
                await asyncio.wait_for(session.turn, 2)
                assert len(replies) == 1 and "コードエディター" in replies[0] and "グラフ" not in replies[0]
                assert vision.detect.await_count == 2
                await request()
                await session._cancel_turn()
                assert session.turn.cancelled() and not screen.inspection_pending and len(replies) == 1
                assert session.state.activity == "idle"
                factory.assert_not_awaited()
            finally:
                await session.close()
    asyncio.run(run())
