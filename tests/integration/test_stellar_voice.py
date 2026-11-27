import asyncio
import base64
import json
from io import BytesIO
import wave

import numpy as np
import pytest
from scipy.io import wavfile

from packages.plugins import voice as plugin
from services import voice as voice_service
from services.core.desktop_voice import DesktopVoice
from services.core.event_bus import EventBus
from services.core.state_manager import StateManager
from services.voice import desktop_audio, stellar


@pytest.mark.parametrize(("cue", "intensity", "requested"), [
    *((name, 0.75, name) for name in stellar.EMOTIONS),
    ("relaxed", 0.3, "soft"), ("confused", 0.5, "surprised"),
    ("curious", 0.5, "surprised"), ("angry", 0, "neutral"),
])
def test_desktop_uses_bundle_emotion_and_preserves_pcm(stellar_pack, monkeypatch, cue, intensity, requested):
    text = "--テスト。"

    async def invoke(command, *, input_data, cwd, env, timeout):
        assert command[:-1] == [stellar_pack / "runtime/bin/python", "-I", "-B", plugin.WORKER, stellar_pack]
        style = json.loads(input_data)
        assert style["reference"] == f"references/{requested}.wav" and style["text"] == text
        assert style["seed"] == (42 if requested == "happy" else 135)
        if requested in ("happy", "sad"):
            assert style["adapter"] == f"adapters/{requested}.safetensors"
            assert style["strength"] == (1 if requested == "happy" else 0.5)
        assert env["HF_HUB_OFFLINE"] == "1" and timeout > 0
        wavfile.write(command[-1], 24000, np.array([0, -0.5, 0.25, 0], dtype=np.float32))

    monkeypatch.setattr(voice_service, "run_local", invoke)
    result = asyncio.run(desktop_audio.synthesize_segment(
        text, japanese=True, backend="stellar", emotion=cue, intensity=intensity))
    with wave.open(BytesIO(result), "rb") as wav:
        assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, 24000)
        assert np.frombuffer(wav.readframes(wav.getnframes()), "<i2").tolist() == [0, -16384, 8192, 0]


@pytest.mark.parametrize("options", [{"emotion": "invented"}, {"intensity": float("nan")},
                                     {"intensity": 1.1}, {"language": "en"}, {"seed": -1}])
def test_invalid_stellar_requests_fail_before_inference(options):
    with pytest.raises(ValueError):
        asyncio.run(stellar.synthesize("もう一度。", **options))


def test_missing_bundle_is_reported_without_substitution(tmp_path, monkeypatch):
    monkeypatch.setenv("ANGELA_TTS_BACKEND", "stellar")
    monkeypatch.setenv("ANGELA_STELLAR_MODEL_DIR", str(tmp_path / "unavailable"))
    with pytest.raises(desktop_audio.SynthesisError, match="emotions_v1"):
        asyncio.run(desktop_audio.synthesize_segment("もしもし。", japanese=True))


def test_replies_freeze_current_turn_style_and_report_only_started_segments(stellar_pack, monkeypatch):
    calls = []

    async def worker(command, *, input_data, **kwargs):
        calls.append(json.loads(input_data))
        wavfile.write(command[-1], 24000, np.full(1200, .1, dtype=np.float32))

    monkeypatch.setenv("ANGELA_TTS_BACKEND", "stellar")
    monkeypatch.setattr(voice_service, "run_local", worker)

    async def chat():
        bus = EventBus()
        voice, state = DesktopVoice(bus, None, None), StateManager(bus)
        playback = []

        async def observe(event):
            data = event["payload"]
            if event["type"] == "voice.playback.begin":
                playback.append(data)
            elif event["type"] == "voice.playback.chunk":
                await voice.handle("voice.playback.ack", dict(epoch=1, offset=data["offset"] + len(base64.b64decode(data["data"]))))

        bus.subscribe(observe)
        await voice.handle("voice.configure", dict(epoch=1, enabled=True))
        for mood in ("happy", "sad", None):
            await state.thinking()
            if mood:
                await state.reaction(emotion=mood)
            await state.begin_speech()
            await bus.publish("chat.reply", text="こちらよ。")
            await state.finish_turn()
            await state.reaction(emotion="angry")
            await voice._job
            data = playback[-1]
            assert data["performance"]["emotion"] == (mood or "neutral")
            previous = voice.diagnostics().get("last_audio_played")
            await voice.handle("voice.playback.started", dict(epoch=1, segment=data["segment"] + 1))
            assert voice.diagnostics().get("last_audio_played") == previous
            await voice.handle("voice.playback.started", dict(epoch=1, segment=data["segment"]))
            played = voice.diagnostics()["last_audio_played"]
            assert (played["plugin"], played["emotion"], played["style"], played["origin"]) == (
                "stellar", mood or "neutral", mood or "neutral", "chat")
            assert played["seed"] == calls[-1]["seed"] == (42 if mood == "happy" else 135)
        await voice.close()

    asyncio.run(chat())


def test_changed_weight_fails_integrity_before_worker(stellar_pack, monkeypatch):
    (stellar_pack / "adapters/happy.safetensors").write_bytes(b"changed")
    monkeypatch.setattr(voice_service, "run_local", lambda *a, **kw: pytest.fail("must verify selected weights"))
    with pytest.raises(desktop_audio.SynthesisError, match="adapters/happy"):
        asyncio.run(desktop_audio.synthesize_segment("テスト。", japanese=True, emotion="happy", intensity=.75))


def test_installed_voice_is_reflected_in_angelas_local_capabilities(stellar_pack, monkeypatch):
    from types import SimpleNamespace
    from services.mind.capabilities import inventory

    monkeypatch.setenv("ANGELA_TTS_BACKEND", "stellar")
    voice = DesktopVoice(EventBus(), None, None)
    voice.enabled = True
    renderer = SimpleNamespace(closed=False, capabilities=set(), screen=None, audio_allowed=True,
                               speech=SimpleNamespace(voice=voice))
    settings = dict(enabled=True, busy=False, silent=False)
    assert inventory(settings, renderer, budget_available=True)["voice.share"]["status"] == "conditional"
    (stellar_pack / "references/happy.wav").unlink()
    assert "happy.wav" in voice.output_status()["plugin"]["error"]
    assert inventory(settings, renderer, budget_available=True)["voice.share"]["status"] == "unavailable"
