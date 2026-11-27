"""Exercise the production desktop voice pipeline, independently of optional model weights."""
import asyncio
import base64
from io import BytesIO
import os
import struct
from unittest.mock import AsyncMock, call
import wave

import pytest

from services.core.desktop_voice import DesktopVoice
from services.core.event_bus import EventBus
from services.voice import desktop_audio as audio


def _wav(rate, pcm):
    buffer = BytesIO()
    with wave.open(buffer, 'wb') as stream:
        stream.setparams((1, 2, rate, 0, 'NONE', ''))
        stream.writeframes(pcm)
    return buffer.getvalue()


def test_explicit_backend_and_local_voice_selection(monkeypatch, tmp_path):
    monkeypatch.setenv("ANGELA_HOME", str(tmp_path))
    monkeypatch.delenv("ANGELA_TTS_BACKEND", raising=False)
    assert audio.synthesis_backend() == "stellar"
    choice = tmp_path / "local_assets/voice/profile.toml"
    choice.parent.mkdir(parents=True)
    choice.write_text('backend = "qwen-luna"\n')
    assert audio.synthesis_backend() == "qwen-luna"
    monkeypatch.setenv("ANGELA_TTS_BACKEND", "qwen")
    assert audio.synthesis_backend() == "qwen"
    monkeypatch.setenv("ANGELA_TTS_BACKEND", "unconfigured")
    with pytest.raises(audio.SynthesisError):
        audio.synthesis_backend()


def test_qwen_uses_turn_emotion_and_final_luna_wave_for_mouth(monkeypatch):
    from services.voice import qwen, rvc

    monkeypatch.setenv("ANGELA_TTS_BACKEND", "qwen-luna")
    source = _wav(24000, bytes(2400))
    final_pcm = b"\x00\x40" * 1600
    synth = AsyncMock(return_value=source)
    convert = AsyncMock(return_value=_wav(40000, final_pcm))
    monkeypatch.setattr(qwen, "synthesize", synth)
    monkeypatch.setattr(rvc, "convert", convert)

    async def exercise():
        bus, sent = EventBus(), []
        voice = DesktopVoice(bus, AsyncMock(), AsyncMock())

        async def receiver(event):
            sent.append(event)
            if event["type"] == "voice.playback.chunk":
                data = event["payload"]
                await voice.handle("voice.playback.ack", {"epoch": 1, "offset":
                    data["offset"] + len(base64.b64decode(data["data"]))})

        bus.subscribe(receiver)
        await voice.handle("voice.configure", {"epoch": 1, "enabled": True})
        await bus.publish("avatar.state", state="thinking")
        await bus.publish("avatar.behavior", activity="conversation", emotion="happy", intensity=0.64,
                          attention="user", gesture_intensity=0.5)
        await bus.publish("chat.reply", text="またね。")
        await bus.publish("chat.reply", text="明日会おう！")
        await bus.publish("avatar.emotion", emotion="sad")
        await bus.publish("chat.reply", text="またね。")
        await bus.publish("speech.end")
        await bus.publish("avatar.emotion", emotion="neutral")
        await voice._job
        assert synth.await_args_list == [
            call("またね。明日会おう！", language="ja", emotion="happy", intensity=0.64, seed=42),
            call("またね。", language="ja", emotion="sad", intensity=0.75, seed=42),
        ]
        assert convert.await_args_list == [call(source), call(source)]
        begin = [item["payload"] for item in sent if item["type"] == "voice.playback.begin"]
        assert len(begin) == 2
        assert all(data["rate"] == 40000 and data["length"] == len(final_pcm) and data["mouth"] == [1.0, 0.0]
                   for data in begin)
        chunks = [base64.b64decode(item["payload"]["data"]) for item in sent if item["type"] == "voice.playback.chunk"]
        assert chunks == [final_pcm, final_pcm]
        assert sent[-1]["type"] == "voice.playback.done"
        assert voice.diagnostics()["last_audio_sent"] == {"backend":"qwen-luna", "rate_hz":40000, "origin":"chat"}
        await voice.close()

    asyncio.run(exercise())


@pytest.mark.parametrize("stage", ["qwen", "luna"])
def test_synthesis_failure_reports_stage_without_substituting_voice(monkeypatch, stage):
    from services.voice import qwen, rvc

    monkeypatch.setenv("ANGELA_TTS_BACKEND", "qwen-luna")
    synth = AsyncMock(return_value=_wav(24000, bytes(2400)),
                      side_effect=TimeoutError() if stage == "qwen" else None)
    convert = AsyncMock(side_effect=RuntimeError("internal diagnostic"))
    monkeypatch.setattr(qwen, "synthesize", synth)
    monkeypatch.setattr(rvc, "convert", convert)

    async def exercise():
        bus, events = EventBus(), []
        voice = DesktopVoice(bus, AsyncMock(), AsyncMock())
        async def observe(event):
            events.append(event)
        bus.subscribe(observe)
        await voice.handle("voice.configure", {"epoch": 1, "enabled": True})
        await bus.publish("chat.reply", text="試聽。")
        await bus.publish("speech.end")
        await voice._job
        assert events[-1]["type"] == "voice.error"
        assert ("Qwen3-TTS" if stage == "qwen" else "Luna") in events[-1]["payload"]["message"]
        assert all(event["type"] != "voice.playback.begin" for event in events)
        assert convert.await_count == int(stage == "luna")
        await voice.close()

    asyncio.run(exercise())


def test_interrupt_reaps_inflight_conversion(monkeypatch):
    from services.voice import qwen, rvc

    monkeypatch.setenv("ANGELA_TTS_BACKEND", "qwen-luna")
    monkeypatch.setattr(qwen, "synthesize", AsyncMock(return_value=_wav(24000, bytes(2400))))
    async def exercise():
        entered, cancelled = asyncio.Event(), asyncio.Event()
        async def slow(_wav):
            entered.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()
        monkeypatch.setattr(rvc, "convert", slow)
        bus = EventBus()
        observer = AsyncMock()
        bus.subscribe(observer)
        voice = DesktopVoice(bus, AsyncMock(), AsyncMock())
        await voice.handle("voice.configure", {"epoch": 1, "enabled": True})
        await bus.publish("chat.reply", text="回覆。")
        await bus.publish("speech.end")
        await asyncio.wait_for(entered.wait(), 1)
        await voice.handle("voice.configure", {"epoch": 2, "enabled": False})
        assert cancelled.is_set()
        assert all(c.args[0]["type"] != "voice.playback.begin" for c in observer.await_args_list)
        await voice.close()
    asyncio.run(exercise())


@pytest.mark.skipif(os.getenv("ANGELA_TEST_LUNA_VOICE") != "1", reason="Requires installed Qwen and Luna runtimes/models")
def test_real_luna_desktop_reply(monkeypatch):
    import numpy as np
    from scipy.signal import resample_poly
    from services.core.state_manager import StateManager

    monkeypatch.setenv("ANGELA_TTS_BACKEND", "qwen-luna")

    async def exercise():
        bus = EventBus()
        voice = DesktopVoice(bus, AsyncMock(), AsyncMock())
        state = StateManager(bus)
        pcm = bytearray()
        output = []
        mouth = []
        errors = []

        async def receiver(event):
            kind, data = event["type"], event["payload"]
            if kind == "voice.playback.begin":
                assert data["rate"] == 40000  # The converted Luna model sample rate.
                mouth.extend(data["mouth"])
            elif kind == "voice.playback.chunk":
                assert data["offset"] == len(pcm)
                pcm.extend(base64.b64decode(data["data"]))
                await voice.handle("voice.playback.ack", {"epoch": data["epoch"], "offset": len(pcm)})
            elif kind == "voice.error":
                errors.append(data["message"])
            output.append(kind)

        bus.subscribe(receiver)
        await voice.handle("voice.configure", {"epoch": 1, "enabled": True})
        await state.thinking()
        await state.reaction(emotion="happy")
        await state.begin_speech()
        await bus.publish("chat.reply", text="準備はできたよ。一緒に行こう。")
        await state.finish_turn()
        await asyncio.wait_for(voice._job, timeout=500)
        assert not errors, errors
        assert len(pcm) >= 40000 and any(abs(sample) > 128 for (sample,) in struct.iter_unpack("<h", pcm))
        # This fixed utterance has generated leading silence. The speaker
        # must receive actual speech soon enough for a short interrupted reply.
        first_300ms = np.frombuffer(pcm, "<i2")[:12000].astype(float)
        assert np.sqrt(np.mean(first_300ms ** 2)) > 32
        expected_length = (len(pcm) // 2 + 1599) // 1600 + 1
        assert len(mouth) == expected_length and max(mouth) > 0.05 and mouth[-1] == 0.0
        assert output[-2:] == ["voice.playback.end", "voice.playback.done"]
        # Non-silent music or garbled speech can pass energy tests. Transcribe the actual
        # Godot-bound output at Whisper's microphone rate, including both model stages.
        samples = resample_poly(np.frombuffer(pcm, "<i2").astype(float), 2, 5)
        microphone = samples.round().clip(-32768, 32767).astype("<i2").tobytes()
        transcript = await audio.recognize(microphone, language="ja")
        assert any(word in transcript for word in ("準備", "じゅんび", "ジュンビ")), transcript
        assert any(word in transcript for word in ("一緒", "いっしょ", "イッショ")), transcript
        await voice.close()

    asyncio.run(exercise())
