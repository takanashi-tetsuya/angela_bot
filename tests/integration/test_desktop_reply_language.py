"""Use the production writer, delivery, voice and evidence gate with local test doubles."""
import asyncio
import base64
from unittest.mock import AsyncMock

import pytest

from services.core.adapters.desktop import DesktopChat
from services.core.chatbot import public_lookup
from services.core.chatbot.final_answer_gate import FinalAnswerGate
from services.core.chatbot.llm.engine import GenerationText
from services.core.chatbot.reply_language import looks_like_japanese
from services.core.chatbot.reply_notices import is_known_failure_notice
from services.core.chatbot.web_search import SearchResult
from services.core.desktop_voice import DesktopVoice
from services.core.event_bus import EventBus
from services.core.state_manager import StateManager
from services.voice import desktop_audio
from tests.integration.test_emotional_voice import _wav
from tests.psychology.test_role_state_integration import make_runtime


@pytest.mark.parametrize(("text", "expected"), [
    ("我是アンジェラ。", False), ("Hello, would you like to visit アンジェラ?", False),
    ("「そうね」", True), ("「Hello」は英語の挨拶よ。", True),
    ("ここを確認してね。\n```python\nprint('good morning')\n```", True),
])
def test_japanese_prose_and_foreign_literals(text, expected):
    assert looks_like_japanese(text) is expected


def streaming_voice(bus, monkeypatch):
    monkeypatch.setenv("ANGELA_TTS_BACKEND", "system")
    voice = DesktopVoice(bus, AsyncMock(), AsyncMock())
    synth = AsyncMock(return_value=_wav(16000, b"\x00\x04" * 320))
    monkeypatch.setattr(desktop_audio, "synthesize_segment", synth)
    events = []

    async def receive(event):
        events.append(event)
        if event["type"] == "voice.playback.chunk":
            data = event["payload"]
            await voice.handle("voice.playback.ack", {"epoch": data["epoch"],
                "offset": data["offset"] + len(base64.b64decode(data["data"]))})

    bus.subscribe(receive)
    return voice, synth, events


@pytest.mark.parametrize("question", ["今天過得怎樣？", "How are you?", "今日はどう？"])
def test_japanese_answer_is_reviewed_spoken_and_committed_verbatim(tmp_path, monkeypatch, question):
    async def exercise():
        answer = "今日は元気よ。"
        runtime, _, writer, _, memory = make_runtime(tmp_path)
        writer.generate_response = AsyncMock(side_effect=[
            GenerationText("I'm fine.", finish_reason="stop"), GenerationText(answer, finish_reason="stop")])
        gate = FinalAnswerGate(audit_engine=None)
        gate._check_natural = AsyncMock(return_value=("approved", [], ""))
        runtime.coordinator.final_answer_gate = gate
        chat, bus = DesktopChat(AsyncMock(return_value=runtime)), EventBus()
        voice, synth, events = streaming_voice(bus, monkeypatch)
        try:
            await voice.handle("voice.configure", {"epoch": 1, "stream": True, "enabled": True})
            await chat.handle(question, bus, StateManager(bus))
            await asyncio.wait_for(voice._job, 3)
            checked = gate._check_natural.await_args.kwargs
            assert checked["draft"] == answer and checked["snapshot"]["language_contract"]["output_language"] == "ja"
            assert writer.generate_response.await_count == 2
            assert all("Japanese" in call.kwargs["system_prompt"] for call in writer.generate_response.await_args_list)
            replies = [e["payload"]["text"] for e in events if e["type"] == "chat.reply"]
            spoken = [e["payload"]["performance"]["text"] for e in events if e["type"] == "voice.playback.begin"]
            assert replies == spoken == [answer]
            assert synth.await_args.args == (answer,) and synth.await_args.kwargs["japanese"]
            assert [(source, delivered) for _, source, delivered, _ in memory.commits] == [(question, answer)]
        finally:
            await voice.close()
            await chat.close()
    asyncio.run(exercise())


def test_web_search_only_delivers_japanese_prose_to_chat_speech_and_captions(tmp_path, monkeypatch):
    async def exercise():
        answer = "美術館は九時に開館するわ。"
        source = SearchResult(title="美術館の案内", excerpt="午前九時に開館。", url="https://example.org/museum")
        search = AsyncMock(return_value=[source])
        monkeypatch.setattr(public_lookup, "search_web", search)
        runtime, _, writer, _, _ = make_runtime(tmp_path)
        writer.generate_response = AsyncMock(return_value=GenerationText(answer + "[1]", finish_reason="stop"))
        chat, bus = DesktopChat(AsyncMock(return_value=runtime)), EventBus()
        voice, synth, events = streaming_voice(bus, monkeypatch)
        try:
            await voice.handle("voice.configure", {"epoch": 1, "stream": True, "enabled": True})
            await chat.handle("/search 美術館の開館時間", bus, StateManager(bus))
            await asyncio.wait_for(voice._job, 3)
            search.assert_awaited_once_with("美術館の開館時間")
            assert any(source.excerpt in msg.content for msg in writer.generate_response.await_args.kwargs["messages"])
            replies = [e["payload"]["text"] for e in events if e["type"] == "chat.reply"]
            captions = [e["payload"]["performance"]["text"] for e in events if e["type"] == "voice.playback.begin"]
            assert replies == captions == [answer]
            assert [call.args[0] for call in synth.await_args_list] == [answer]
        finally:
            await voice.close()
            await chat.close()
    asyncio.run(exercise())


def test_japanese_retry_is_bounded_and_rejected_draft_is_never_committed(tmp_path):
    async def exercise():
        runtime, _, writer, _, memory = make_runtime(tmp_path)
        writer.generate_response = AsyncMock(return_value=GenerationText("你好。", finish_reason="stop"))
        chat, bus = DesktopChat(AsyncMock(return_value=runtime)), EventBus()
        events = []
        async def receive(event):
            events.append(event)
        bus.subscribe(receive)
        try:
            await chat.handle("你好", bus, StateManager(bus))
            assert writer.generate_response.await_count == 2
            reply, = [e["payload"]["text"] for e in events if e["type"] == "chat.reply"]
            assert looks_like_japanese(reply) and is_known_failure_notice(reply)
            assert memory.commits[0][2] == reply
        finally:
            await chat.close()
    asyncio.run(exercise())


def test_reviewer_rewrite_in_another_language_is_never_sent_or_committed(tmp_path):
    async def exercise():
        runtime, _, writer, _, memory = make_runtime(tmp_path)
        writer.generate_response = AsyncMock(return_value=GenerationText("今日は元気よ。", finish_reason="stop"))
        rewriter = AsyncMock()
        rewriter.generate_response.return_value = GenerationText("Completely different reply.", finish_reason="stop")
        gate = FinalAnswerGate(audit_engine=None, rewrite_engine=rewriter)
        gate._check_natural = AsyncMock(side_effect=[("rejected", [], "insufficient evidence"), ("approved", [], "")])
        runtime.coordinator.final_answer_gate = gate
        chat, bus = DesktopChat(AsyncMock(return_value=runtime)), EventBus()
        received = []
        async def receive(event):
            if event["type"] == "chat.reply":
                received.append(event["payload"]["text"])
        bus.subscribe(receive)
        try:
            await chat.handle("早安", bus, StateManager(bus))
            assert rewriter.generate_response.await_count == 1
            assert len(received) == 1 and is_known_failure_notice(received[0]) and looks_like_japanese(received[0])
            assert not memory.commits
        finally:
            await chat.close()
    asyncio.run(exercise())


def test_microphone_uses_concise_writer_and_keeps_text_turn_context(tmp_path):
    from types import SimpleNamespace
    from services.core.chatbot.web_terms import classify_chat_turn

    async def exercise():
        runtime, _, main, _, memory = make_runtime(tmp_path)
        main.generate_response = AsyncMock(return_value=GenerationText("ハルという名前ね。", finish_reason="stop"))
        voice_engine = SimpleNamespace(generate_response=AsyncMock(
            return_value=GenerationText("ええ、ハル。聞こえているわ。", finish_reason="stop")))
        runtime.coordinator.voice_chat_engine = voice_engine
        classifier_model = SimpleNamespace(generate_response=AsyncMock(
            side_effect=AssertionError("a simple microphone check does not require a routing model")))
        chat = DesktopChat(AsyncMock(return_value=runtime))
        bus = EventBus()
        try:
            await chat.handle("ハルと呼んで。", bus, StateManager(bus))
            runtime.turn_classifier = classify_chat_turn
            runtime.web_term_engine = classifier_model
            await chat.handle("マイクでわたしの声が聞こえていますか？", bus, StateManager(bus), voice_turn=True)
            classifier_model.generate_response.assert_not_awaited()
            voice_engine.generate_response.assert_awaited_once()
            main.generate_response.assert_awaited_once()
            call = voice_engine.generate_response.await_args.kwargs
            assert any(item.content == "ハルと呼んで。" for item in call["messages"])
            assert "voice conversation" in call["system_prompt"] and "Japanese" in call["system_prompt"]
            assert call["deadline_seconds"] <= 15
            assert memory.commits[-1][2] == "ええ、ハル。聞こえているわ。"
        finally:
            await chat.close()
    asyncio.run(exercise())


def test_spoken_followup_keeps_delivered_history_when_encoder_is_unavailable(tmp_path):
    async def exercise():
        runtime, _, writer, _, memory = make_runtime(tmp_path)
        answers = ["ほうじ茶ね。", "さっき話していたのは、ほうじ茶ね。"]
        writer.generate_response = AsyncMock(side_effect=[GenerationText(text, finish_reason="stop") for text in answers])
        chat = DesktopChat(AsyncMock(return_value=runtime))
        bus = EventBus()
        try:
            await chat.handle("今朝はほうじ茶を飲んだ。", bus, StateManager(bus), voice_turn=True)
            memory.recall = AsyncMock(side_effect=FileNotFoundError("synthetic missing encoder"))
            await chat.handle("何を飲んだか覚えてる？", bus, StateManager(bus), voice_turn=True)
            call = writer.generate_response.await_args.kwargs
            assert any(item.content == "今朝はほうじ茶を飲んだ。" for item in call["messages"])
            assert "Long-term memory is unavailable" in call["system_prompt"]
            assert [row[2] for row in memory.commits] == answers
        finally:
            await chat.close()
    asyncio.run(exercise())
