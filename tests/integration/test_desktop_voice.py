import asyncio
from fractions import Fraction
import os
from pathlib import Path
import shutil
import subprocess
from unittest.mock import AsyncMock

import pytest

from services.core.desktop_voice import DesktopVoice
from services.core.event_bus import EventBus
from services.voice import desktop_audio as audio

ROOT = Path(__file__).resolve().parents[2]


def test_disabled_microphone_messages_do_not_disturb_typed_chat_or_speech(monkeypatch):
    from services.core.agent import DesktopSession
    monkeypatch.setenv("ANGELA_TTS_BACKEND", "qwen-custom")

    async def exercise():
        session = DesktopSession(None, AsyncMock(), EventBus())
        session.autonomy = AsyncMock()
        blocked = asyncio.Event()
        session.turn = asyncio.create_task(blocked.wait())
        voice = session.voice
        await voice.handle("voice.configure", {"enabled": True, "stream": True, "epoch": 1})
        voice._expected_ack = 320
        callbacks = AsyncMock()
        monkeypatch.setattr(voice, "_microphone_state", callbacks)
        messages = [
            ("voice.microphone", {"enabled": True, "epoch": 1}),
            ("voice.capture.begin", {"language": "ja", "stream": True, "epoch": 2}),
            ("voice.capture.chunk", {"offset": 0, "data": "AQA=", "epoch": 2}),
            ("voice.capture.end", {"epoch": 2}),
            ("voice.interrupt", {"epoch": 3}),
        ]
        try:
            for kind, payload in messages:
                await session.handle({"type": kind, "payload": payload})
                # The voice facade also enforces policy for direct in-process callers.
                await voice.handle(kind, payload)
            callbacks.assert_not_awaited()
            session.autonomy.user_interaction.assert_not_awaited()
            assert not session.turn.done() and voice.epoch == 1 and voice.enabled and not voice.capturing
            assert not voice.prioritizes_conversation() and voice.available_for_performance()
            assert voice.diagnostics() == {"experimental_microphone": False, "microphone": False, "turn": {},
                                           "configured_backend": "qwen-custom"}
            await session.handle({"type": "voice.playback.ack", "payload": {"epoch": 1, "offset": 320}})
            assert voice._ack.is_set()
        finally:
            blocked.set()
            await session.turn
            await voice.close()

    asyncio.run(exercise())


def test_default_voice_initialization_does_not_load_microphone_or_recognizer():
    import sys
    code = """
import asyncio, sys
from services.core.agent import DesktopSession
from services.core.event_bus import EventBus
session = DesktopSession(None, None, EventBus())
asyncio.run(session.handle({"type": "voice.capture.begin", "payload": {"epoch": 1, "stream": True}}))
assert {"services.core.desktop_microphone", "services.voice.live_transcription", "services.voice.asr"}.isdisjoint(sys.modules)
"""
    subprocess.run([sys.executable, "-c", code], cwd=ROOT, check=True, timeout=20)


@pytest.mark.parametrize(("capture", "language"), [({"language": "zh"}, "zh"), ({}, "ja"), ({"language": "auto"}, "auto")])
def test_capture_language_reaches_recognizer_independently_of_japanese_speech(monkeypatch, capture, language):
    monkeypatch.setenv("ANGELA_TTS_BACKEND", "system")
    from services.core.event_bus import encode_message

    async def exercise():
        bus = EventBus()
        recognize = AsyncMock(return_value="回答")
        speak = AsyncMock(side_effect=audio.SynthesisError("test"))
        submit = AsyncMock()
        monkeypatch.setattr(audio, "recognize", recognize)
        voice = DesktopVoice(bus, submit, AsyncMock(), experimental_microphone=True)
        monkeypatch.setattr(audio, "synthesize_segment", speak)
        begin = {"epoch": 1, **capture}
        encode_message({"type": "voice.capture.begin", "payload": begin})
        await voice.handle("voice.capture.begin", begin)
        await voice.handle("voice.capture.chunk", {"epoch": 1, "offset": 0, "data": "AQA="})
        await voice.handle("voice.capture.end", {"epoch": 1})
        await voice._job
        recognize.assert_awaited_once_with(b"\x01\x00", language=language)
        submit.assert_awaited_once_with("回答")
        await bus.publish("avatar.state", state="thinking")
        await bus.publish("chat.reply", text="回答")
        await bus.publish("speech.end")
        await voice._job
        assert speak.await_args.args == ("回答",) and speak.await_args.kwargs["japanese"] is True
        await voice.close()

    asyncio.run(exercise())


def test_audio_bounds_interrupt_and_disconnect(monkeypatch):
    async def exercise():
        bus = EventBus()
        turn_stops, events, texts = [], [], []
        async def stop():
            turn_stops.append(True)
        async def submit(text):
            texts.append(text)
        async def see(event):
            events.append(event)
        bus.subscribe(see)
        voice = DesktopVoice(bus, submit, stop, experimental_microphone=True)
        await voice.handle("voice.capture.begin", {"epoch": 1})
        await voice.handle("voice.capture.chunk", {"epoch": 1, "offset": 10, "data": "AAAA"})
        assert events[-1]["type"] == "voice.error"
        await voice.handle("voice.capture.begin", {"epoch": 2})
        await voice.handle("voice.capture.chunk", {"epoch": 1, "offset": 0, "data": "AAAA"})
        assert voice.capturing and voice.diagnostics()["turn"]["audio_received_ms"] == 0
        entered, stopped = asyncio.Event(), asyncio.Event()
        async def recognize(_pcm, *, language):
            entered.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()
        monkeypatch.setattr(audio, "recognize", recognize)
        await voice.handle("voice.capture.chunk", {"epoch": 2, "offset": 0, "data": "AQA="})
        await voice.handle("voice.capture.end", {"epoch": 2})
        await entered.wait()
        await voice.handle("voice.capture.begin", {"epoch": 3})
        assert stopped.is_set() and not texts and len(turn_stops) == 3
        await voice.close()
        await bus.publish("chat.reply", text="closed")
        assert not voice.capturing and not voice._reply
    asyncio.run(exercise())


def test_native_voice_turns_and_interruption(tmp_path, monkeypatch):
    """Exercise the real renderer audio bus, whisper.cpp, Open JTalk, WS and mock chat."""
    import numpy as np
    from scipy.signal import resample_poly

    from apps.desktop.launcher import enable_experimental_microphone, find_godot
    from services.core.agent import DesktopAgent
    from services.voice import find_executable

    engine = find_godot(os.getenv("GODOT_BIN"))
    model = Path(os.environ.get("ANGELA_WHISPER_MODEL", ROOT / "data/models/whisper/ggml-tiny-q5_1.bin"))
    try:
        find_executable("whisper-cli")
        audio._japanese_engine()
    except FileNotFoundError:
        pytest.skip("Local Japanese voice engines are not installed")
    if not engine or not model.is_file():
        pytest.skip("Install Godot and a multilingual whisper.cpp model")
    monkeypatch.setenv("ANGELA_WHISPER_MODEL", str(model.resolve()))
    monkeypatch.setenv("ANGELA_TTS_BACKEND", "system")  # This Japanese ASR fixture uses Open JTalk.
    work = tmp_path / "project"
    shutil.copytree(ROOT / "apps/desktop", work, ignore=shutil.ignore_patterns(".godot", "__pycache__"))
    enable_experimental_microphone(work)
    env = dict(os.environ, ANGELA_DESKTOP_TOKEN="voice-fixture", ANGELA_AVATAR_PATH="", ANGELA_MOTION_DIR="",
               XDG_CONFIG_HOME=str(tmp_path / "config"), XDG_DATA_HOME=str(tmp_path / "data"),
               XDG_CACHE_HOME=str(tmp_path / "cache"), ANGELA_TEST_PCM=str(tmp_path / "fixture.pcm"))
    cmd = [engine, "--headless", "--path", str(work)]
    imported = subprocess.run([*cmd, "--import"], env=env, capture_output=True, text=True, timeout=60)
    assert imported.returncode == 0 and "ERROR:" not in imported.stderr, imported.stderr

    class NoTools:
        def close(self):
            pass

    async def exercise():
        # Round-trip a licensed, locally generated test utterance through actual mixer samples.
        wav = await audio.synthesize_segment("東京の天気を教えてください。", japanese=True)
        rate, pcm, _ = audio.playback_data(wav)
        ratio = Fraction(audio.RATE, rate)
        samples = resample_poly(np.frombuffer(pcm, "<i2").astype(float), ratio.numerator, ratio.denominator)
        Path(env["ANGELA_TEST_PCM"]).write_bytes(samples.round().clip(-32768, 32767).astype("<i2").tobytes())
        agent = DesktopAgent("voice-fixture", mock=True, gateway_factory=NoTools, experimental_microphone=True)
        try:
            env["ANGELA_DESKTOP_PORT"] = str(await agent.start(0))
            child = await asyncio.create_subprocess_exec(*cmd, "--audio-driver", "Dummy", "--script",
                str(Path(__file__).with_name("godot_voice_probe.gd")), env=env,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            try:
                output, _ = await asyncio.wait_for(child.communicate(), 75)
            finally:
                if child.returncode is None:
                    child.kill()
                    await child.wait()
            log = output.decode(errors="replace")
            assert child.returncode == 0 and "ERROR:" not in log, log
            # A short utterance may finish before a provisional hypothesis is ready.
            # Both final transcripts, real playback and interruption are required.
            assert log.count("VOICE TRANSCRIPT 東京") == 2 and "VOICE PASSED true true" in log, log
        finally:
            await agent.close()
    asyncio.run(exercise())


def test_typed_turn_replaces_capture_and_empty_answer_releases_listening():
    async def exercise():
        bus, output = EventBus(), []
        async def stop():
            return None
        async def observe(event):
            output.append(event["type"])
        voice = DesktopVoice(bus, None, stop, experimental_microphone=True)
        bus.subscribe(observe)
        await voice.handle("voice.capture.begin", {"epoch": 1})
        await voice.handle("voice.capture.chunk", {"epoch": 1, "offset": 0, "data": "AQA="})
        # An unrelated tool's activity has no authority to close a recording.
        await bus.publish("avatar.state", state="working")
        await bus.publish("avatar.state", state="idle")
        assert voice.capturing and "voice.playback.done" not in output
        await bus.publish("avatar.state", state="thinking")
        assert not voice.capturing and "voice.playback.reset" in output
        await bus.publish("avatar.state", state="idle")
        assert output.count("voice.playback.done") == 1
        await voice.close()
    asyncio.run(exercise())
