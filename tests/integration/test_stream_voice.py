"""Streaming recognition, clause delivery and interruption on the production session bus."""
import asyncio
import base64
from io import BytesIO
import os
from pathlib import Path
from unittest.mock import AsyncMock, Mock
import wave

import pytest

from services.core.desktop_voice import DesktopVoice
from services.core.event_bus import EventBus, encode_message
from services.voice import desktop_audio as audio
from services.voice.live_transcription import LiveTranscription


async def send_pcm(voice, pcm, offset=0):
    for i in range(0, len(pcm), audio.CHUNK_BYTES):
        data = audio.encode_chunk(pcm[i:i + audio.CHUNK_BYTES])
        await voice.handle("voice.capture.chunk", {"epoch": voice.epoch, "offset": offset + i, "data": data})


def test_partial_is_replaceable_private_to_session_and_final_submitted_once(monkeypatch):
    async def check():
        bus, events, submit = EventBus(), [], AsyncMock()
        seen = asyncio.Event()
        async def observe(event):
            events.append(event)
            if event["type"] == "voice.transcript.partial":
                seen.set()
        bus.subscribe(observe)
        voice = DesktopVoice(bus, submit, AsyncMock(), experimental_microphone=True)
        monkeypatch.setattr(LiveTranscription, "step", 4)
        monkeypatch.setattr(audio, "recognize_preview", AsyncMock(return_value="こんに"))
        monkeypatch.setattr(audio, "recognize", AsyncMock(return_value="こんにちは"))
        begin = {"epoch": 1, "stream": True, "language": "ja"}
        encode_message({"type": "voice.capture.begin", "payload": begin})
        await voice.handle("voice.capture.begin", begin)
        await send_pcm(voice, bytes(4))
        await asyncio.wait_for(seen.wait(), 2)
        submit.assert_not_awaited()
        await send_pcm(voice, bytes(4), offset=4)
        await asyncio.sleep(0)
        await voice.handle("voice.capture.end", {"epoch": 1})
        await voice.handle("voice.capture.end", {"epoch": 1})
        await voice._job
        assert [(e["type"], e["payload"]["text"]) for e in events] == [
            ("voice.transcript.partial", "こんに"), ("voice.transcript", "こんにちは")]
        submit.assert_awaited_once_with("こんにちは")
        await voice.close()
    asyncio.run(check())


def test_long_utterance_uses_bounded_windows_and_absolute_offsets(monkeypatch):
    async def check():
        bus, submit, calls = EventBus(), AsyncMock(), []
        voice = DesktopVoice(bus, submit, AsyncMock(), experimental_microphone=True)
        monkeypatch.setattr(audio, "MAX_RECORDING", 80)
        async def recognize(pcm, *, language):
            calls.append(pcm)
            return {b"a": "第一段", b"b": "第二段", b"c": "結尾"}[pcm[:1]]
        monkeypatch.setattr(audio, "recognize", recognize)
        await voice.handle("voice.capture.begin", {"epoch": 1, "stream": True})
        for i, block in enumerate((b"a" * 80, b"b" * 80, b"c" * 20)):
            await send_pcm(voice, block, offset=80 * i)
        await voice.handle("voice.capture.end", {"epoch": 1})
        await voice._job
        assert calls == [b"a" * 80, b"b" * 80, b"c" * 20]
        submit.assert_awaited_once_with("第一段第二段結尾")
        await voice.close()
    asyncio.run(check())


def test_disabling_capture_cancels_inflight_asr_and_empty_turn_stays_live(monkeypatch):
    async def check():
        entered, reaped = asyncio.Event(), asyncio.Event()
        async def preview(pcm, *, language):
            entered.set()
            try:
                await asyncio.Future()
            finally:
                reaped.set()
        monkeypatch.setattr(LiveTranscription, "step", 4)
        monkeypatch.setattr(audio, "recognize_preview", preview)
        submit, events = AsyncMock(), []
        bus = EventBus()
        async def observe(event):
            events.append(event["type"])
        bus.subscribe(observe)
        voice = DesktopVoice(bus, submit, AsyncMock(), experimental_microphone=True)
        await voice.handle("voice.capture.begin", {"epoch": 1, "stream": True})
        await send_pcm(voice, bytes(4))
        await asyncio.wait_for(entered.wait(), 1)
        await voice.handle("voice.configure", {"epoch": 2, "enabled": False})
        assert reaped.is_set() and not events
        await voice.handle("voice.capture.end", {"epoch": 1})
        await voice.handle("voice.capture.begin", {"epoch": 3, "stream": True})
        await voice.handle("voice.capture.end", {"epoch": 3})
        await voice._job
        assert events == ["voice.playback.done"] and voice.enabled
        submit.assert_not_awaited()
        await voice.close()
    asyncio.run(check())


def test_first_clause_is_playable_before_speech_end_and_barge_in_cancels_queue(monkeypatch):
    monkeypatch.setenv("ANGELA_TTS_BACKEND", "system")
    async def check():
        wav = BytesIO()
        with wave.open(wav, "wb") as out:
            out.setparams((1, 2, audio.RATE, 0, "NONE", ""))
            out.writeframes(b"\x00\x02" * 320)
        first, started, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def synthesize(text, **style):
            if text == "まず話そう。":
                assert style["emotion"] == "happy"
                return wav.getvalue()
            assert text == "次の一言。" and style["emotion"] == "sad"
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()
        monkeypatch.setattr(audio, "synthesize_segment", synthesize)
        bus, events = EventBus(), []
        voice = DesktopVoice(bus, AsyncMock(), AsyncMock(), experimental_microphone=True)
        async def receiver(event):
            events.append(event)
            kind, p = event["type"], event["payload"]
            if kind == "voice.playback.chunk":
                await voice.handle("voice.playback.ack", {"epoch": p["epoch"],
                                   "offset": p["offset"] + len(base64.b64decode(p["data"]))})
            if kind == "voice.playback.end":
                first.set()
        bus.subscribe(receiver)
        await voice.handle("voice.configure", {"epoch": 1, "stream": True, "enabled": True})
        await bus.publish("avatar.state", state="thinking")
        await bus.publish("avatar.emotion", emotion="happy")
        await bus.publish("chat.reply", text="まず")
        assert not any(e["type"] == "voice.playback.begin" for e in events)
        await bus.publish("chat.reply", text="話そう。")
        await asyncio.wait_for(first.wait(), 2)
        begin, = [e["payload"] for e in events if e["type"] == "voice.playback.begin"]
        assert begin["performance"] == {"text": "まず話そう。", "emotion": "happy", "intensity": 0.75}
        assert "speech.end" not in [e["type"] for e in events]
        await bus.publish("avatar.emotion", emotion="sad")
        await bus.publish("chat.reply", text="次の一言。あと一つ")
        await bus.publish("speech.end")
        await asyncio.wait_for(started.wait(), 2)
        await voice.handle("voice.capture.begin", {"epoch": 2, "stream": True})
        assert cancelled.is_set() and voice.capturing and voice.diagnostics()["turn"]["audio_received_ms"] == 0
        assert not any(e["type"] == "voice.playback.done" for e in events)
        await voice.close()
    asyncio.run(check())


def test_clause_boundaries_and_trailing_punctuation():
    assert audio.ready_clauses("這句。還有") == (["這句。"], "還有")
    assert audio.ready_clauses("The value is 3.14. More") == (["The value is 3.14."], " More")
    assert audio.ready_clauses("最後一句", final=True) == (["最後一句"], "")
    ready, rest = audio.ready_clauses("子" * 243, final=True)
    assert not rest and list(map(len, ready)) == [120, 120, 3]


@pytest.mark.skipif(os.getenv("ANGELA_TEST_LUNA_VOICE") != "1", reason="Requires installed local Luna speech sample and Whisper")
@pytest.mark.parametrize("language", ["zh", "ja"])
def test_native_live_transcription(language):
    """Feed a real 40 kHz Qwen+Luna utterance at microphone speed, before end-of-speech."""
    import numpy as np
    from scipy.signal import resample_poly

    sample = Path(__file__).resolve().parents[2] / f"local_assets/voice/previews/{language}-happy.wav"
    rate, raw, _ = audio.playback_data(sample.read_bytes())
    assert rate == 40000
    pcm = resample_poly(np.frombuffer(raw, "<i2").astype(float), 2, 5).round().clip(-32768, 32767).astype("<i2").tobytes()
    async def check():
        partials = []
        async def receive(event):
            if event["type"] == "voice.transcript.partial":
                partials.append(event["payload"]["text"])
        bus, submit = EventBus(), AsyncMock()
        bus.subscribe(receive)
        voice = DesktopVoice(bus, submit, AsyncMock(), experimental_microphone=True)
        await voice.handle("voice.capture.begin", {"epoch": 1, "stream": True, "language": language})
        step = audio.RATE * 2 // 5
        for offset in range(0, len(pcm), step):
            data = pcm[offset:offset + step]
            await send_pcm(voice, data, offset=offset)
            await asyncio.sleep(len(data) / (audio.RATE * 2))
        assert any(text.strip() for text in partials)
        submit.assert_not_awaited()
        await voice.handle("voice.capture.end", {"epoch": 1})
        await asyncio.wait_for(voice._job, 60)
        submit.assert_awaited_once()
        final = submit.await_args.args[0]
        if language == "ja":
            assert "準備" in final and "一緒" in final, final
        else:
            assert any(word in final for word in ("準備", "准备")) and "一起" in final, final
        await voice.close()
    asyncio.run(check())


def test_voice_toggle_with_read_aloud_still_enabled_cancels_only_the_spoken_turn(monkeypatch):
    async def check():
        stop, submit = AsyncMock(), AsyncMock()
        voice = DesktopVoice(EventBus(), submit, stop, experimental_microphone=True)
        monkeypatch.setattr(audio, "recognize", AsyncMock(return_value="你好"))
        await voice.handle("voice.capture.begin", {"epoch": 1, "language": "zh", "stream": True})
        await send_pcm(voice, bytes(4))
        await voice.handle("voice.capture.end", {"epoch": 1})
        await voice._job
        submit.assert_awaited_once_with("你好")
        await voice.bus.publish("avatar.state", state="thinking")
        await voice.handle("voice.configure", {"epoch": 2, "enabled": True, "stream": True})
        assert stop.await_count == 2  # Capture onset and microphone off during that turn.
        await voice.bus.publish("avatar.state", state="thinking")
        await voice.handle("voice.configure", {"epoch": 3, "enabled": True})
        assert stop.await_count == 2  # A subsequent keyboard conversation continues.
        await voice.close()
    asyncio.run(check())


def test_luna_warms_on_mic_open_and_releases_on_mic_close_or_disconnect(monkeypatch):
    from services.voice import rvc

    session_factory = Mock(spec=rvc.LunaSession)
    sessions = [Mock(spec=rvc.LunaSession) for _ in range(2)]
    session_factory.side_effect = sessions
    monkeypatch.setattr(rvc, "LunaSession", session_factory)
    monkeypatch.setenv("ANGELA_TTS_BACKEND", "qwen-luna")

    async def check():
        voice = DesktopVoice(EventBus(), AsyncMock(), AsyncMock(), experimental_microphone=True)
        await voice.handle("voice.configure", {"epoch": 1, "enabled": True, "stream": True})
        session_factory.assert_not_called()  # Read-aloud can run with the microphone closed.
        await voice.handle("voice.microphone", {"epoch": 1, "enabled": True})
        sessions[0].warm.assert_called_once_with()
        assert voice.diagnostics() == {"experimental_microphone": True, "microphone": True, "turn": {},
                                       "configured_backend": "qwen-luna"}
        assert not voice.prioritizes_conversation()

        await voice.handle("voice.capture.begin", {"epoch": 2, "stream": True})
        await voice.handle("voice.microphone", {"epoch": 1, "enabled": False})
        sessions[0].close.assert_not_awaited()
        session_factory.assert_called_once_with()
        assert voice.prioritizes_conversation()

        await voice.handle("voice.configure", {"epoch": 3, "enabled": True, "stream": True})
        await voice.handle("voice.microphone", {"epoch": 3, "enabled": False})
        sessions[0].close.assert_awaited_once_with()
        assert voice.enabled and not voice.diagnostics()["microphone"]
        assert not voice.prioritizes_conversation()
        # A renderer without the explicit mic-open event still warms on speech onset.
        await voice.handle("voice.capture.begin", {"epoch": 4, "stream": True})
        sessions[1].warm.assert_called_once_with()
        await voice.close()
        sessions[1].close.assert_awaited_once_with()
        assert not voice.diagnostics()["microphone"]

    asyncio.run(check())


@pytest.mark.parametrize("level, expected_notice", [(220, True), (-220, True), (0, False)])
def test_unrecognized_input_releases_listening_and_explains_detected_sound(monkeypatch, level, expected_notice):
    monkeypatch.setenv("ANGELA_TTS_BACKEND", "system")
    monkeypatch.setattr(audio, "recognize", AsyncMock(side_effect=["", "もう一度"]))

    async def check():
        bus, submit, received = EventBus(), AsyncMock(), []
        async def observe(event):
            received.append(event)
        bus.subscribe(observe)
        voice = DesktopVoice(bus, submit, AsyncMock(), experimental_microphone=True)
        block = level.to_bytes(2, "little", signed=True) * (audio.RATE // 4)
        await voice.handle("voice.capture.begin", {"epoch": 1, "stream": True})
        await send_pcm(voice, block)
        await voice.handle("voice.capture.end", {"epoch": 1})
        await voice._job
        assert [e["type"] for e in received] == (["voice.error"] if expected_notice else []) + ["voice.playback.done"]
        if expected_notice:
            assert "仍在聆聽" in received[0]["payload"]["message"]
        assert voice.diagnostics()["turn"]["stage"] == "no_speech"
        assert voice.diagnostics()["microphone"] and not voice.prioritizes_conversation()
        submit.assert_not_awaited()
        await voice.handle("voice.capture.begin", {"epoch": 2, "stream": True})
        await send_pcm(voice, block)
        await voice.handle("voice.capture.end", {"epoch": 2})
        await voice._job
        submit.assert_awaited_once_with("もう一度")
        await voice.close()

    asyncio.run(check())


def test_voice_status_reports_first_stage_timings_and_prioritizes_active_turn(tmp_path, monkeypatch):
    from services.autonomy.runtime import DesktopAutonomy
    from services.core import desktop_voice

    async def check():
        now = 10.0
        entered_asr, finish_asr, entered_tts = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def recognize(_pcm, *, language):
            entered_asr.set()
            await finish_asr.wait()
            return "個人的な質問"
        async def synthesize(_text, **_options):
            entered_tts.set()
            await asyncio.Future()
        monkeypatch.setattr(desktop_voice, "monotonic", lambda: now)
        monkeypatch.setattr(audio, "recognize", recognize)
        monkeypatch.setattr(audio, "synthesize_segment", synthesize)
        monkeypatch.setenv("ANGELA_TTS_BACKEND", "system")
        bus, submit = EventBus(), AsyncMock()
        voice = DesktopVoice(bus, submit, AsyncMock(), experimental_microphone=True)
        runtime = DesktopAutonomy(tmp_path / "autonomy.sqlite", bus, voice)
        try:
            assert await runtime._local_screen_request("voice-status") == {
                "experimental_microphone": True, "microphone": False, "turn": {}, "configured_backend": "system"}
            await voice.handle("voice.capture.begin", {"epoch": 1, "stream": True})
            assert voice.prioritizes_conversation()
            assert voice.diagnostics()["turn"] == {"epoch": 1, "stage": "listening", "audio_received_ms": 0}
            await send_pcm(voice, bytes(audio.RATE * 2 // 10))
            assert voice.diagnostics()["turn"]["audio_received_ms"] == 100
            await voice.handle("voice.capture.end", {"epoch": 1})
            await asyncio.wait_for(entered_asr.wait(), 1)
            assert voice.prioritizes_conversation() and voice.diagnostics()["turn"]["stage"] == "recognizing"
            await voice.handle("voice.playback.started", {"epoch": 1})
            now += 0.25
            finish_asr.set()
            await voice._job
            assert voice.prioritizes_conversation() and voice.diagnostics()["turn"]["stage"] == "thinking"
            submit.assert_awaited_once_with("個人的な質問")
            await bus.publish("avatar.state", state="thinking")
            now += 0.25
            await bus.publish("chat.reply", text="個人的な答え。")
            assert voice.diagnostics()["turn"]["stage"] == "synthesizing"
            await asyncio.wait_for(entered_tts.wait(), 1)
            await bus.publish("speech.end")
            assert voice.prioritizes_conversation()  # The queued audio is still being generated.
            now += 0.25
            await voice.handle("voice.playback.started", {"epoch": 1})
            now += 5.0
            await voice.handle("voice.playback.started", {"epoch": 1})
            assert await runtime._local_screen_request("voice-status") == {
                "experimental_microphone": True, "microphone": True, "configured_backend": "system",
                "turn": {"epoch": 1, "stage": "playback_started", "end_to_asr_ms": 250,
                         "end_to_reply_ms": 500, "end_to_playback_ms": 750},
            }
            await voice.handle("voice.capture.begin", {"epoch": 2, "stream": True})
            await voice.handle("voice.playback.started", {"epoch": 1})
            assert voice.diagnostics()["turn"] == {"epoch": 2, "stage": "listening", "audio_received_ms": 0}
        finally:
            await voice.close()
            await runtime.close()
        assert not voice.prioritizes_conversation()

    asyncio.run(check())


@pytest.mark.skipif(os.getenv("ANGELA_TEST_LUNA_VOICE") != "1", reason="Requires local Qwen, Luna and Whisper models")
def test_real_streamed_japanese_clause_is_playable_before_turn_ends(monkeypatch):
    """Exercise the desktop's chosen voice, its lip track and subtitle, before the next chat delta."""
    import numpy as np
    from scipy.signal import resample_poly
    from services.voice import qwen

    monkeypatch.setenv("ANGELA_TTS_BACKEND", "qwen-luna")
    synthesize = qwen.synthesize
    async def fixed_seed(text, **style):
        return await synthesize(text, seed=42, **style)
    monkeypatch.setattr(qwen, "synthesize", fixed_seed)

    async def check():
        bus = EventBus()
        voice = DesktopVoice(bus, AsyncMock(), AsyncMock())
        complete, pcm, begins, errors = asyncio.Event(), bytearray(), [], []
        async def receive(event):
            kind, data = event["type"], event["payload"]
            if kind == "voice.playback.begin":
                begins.append(data)
            elif kind == "voice.playback.chunk":
                assert data["offset"] == len(pcm)
                pcm.extend(base64.b64decode(data["data"]))
                await voice.handle("voice.playback.ack", {"epoch": data["epoch"], "offset": len(pcm)})
            elif kind == "voice.playback.end":
                complete.set()
            elif kind == "voice.error":
                errors.append(data["message"])
                complete.set()
        bus.subscribe(receive)
        await voice.handle("voice.configure", {"epoch": 1, "enabled": True, "stream": True})
        await bus.publish("avatar.state", state="thinking")
        await bus.publish("avatar.emotion", emotion="happy")
        started = asyncio.get_running_loop().time()
        await bus.publish("chat.reply", text="準備はできたよ。")
        await asyncio.wait_for(complete.wait(), timeout=500)
        elapsed = asyncio.get_running_loop().time() - started
        assert not errors, errors
        begin, = begins
        assert begin["performance"]["text"] == "準備はできたよ。"
        assert begin["rate"] == 40000 and len(pcm) == begin["length"] and max(begin["mouth"]) > 0.05
        await bus.publish("speech.end")
        await voice._job
        samples = resample_poly(np.frombuffer(pcm, "<i2").astype(float), 2, 5)
        spoken = await audio.recognize(samples.round().clip(-32768, 32767).astype("<i2").tobytes(), language="ja")
        assert any(word in spoken for word in ("準備", "じゅんび", "ジュンビ")), spoken
        print(f"Luna clause available after {elapsed:.2f} s for {len(pcm) / 80000:.2f} s audio; ASR={spoken}")
        await voice.close()
    asyncio.run(check())
