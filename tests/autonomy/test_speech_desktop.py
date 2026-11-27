"""Exercise the negotiated controls, actual Godot player and keyboard interruption."""
import base64
import json
from concurrent.futures import Future
import os
from pathlib import Path
import subprocess
from threading import Event, Thread
import time

import pytest
from websockets.sync.server import serve

from tests.integration.test_godot_desktop import desktop_project
from services.autonomy.model import Settings


def test_autonomous_settings_and_interruption_in_real_desktop(desktop_project):
    command, env = desktop_project
    done = Future()
    observed = Event()
    ident = "102030405060708090a0b0c0d0e0f001"

    def peer(socket):
        def emit(kind, **payload):
            socket.send(json.dumps(dict(type=kind, payload=payload)))

        def expect(kind, **values):
            for _ in range(12):
                packet = json.loads(socket.recv(timeout=4))
                if packet["type"] == kind and all(packet["payload"].get(k) == v for k, v in values.items()):
                    return packet["payload"]
                assert packet["type"] in {"autonomy.ready", "autonomy.presence"}, packet
            raise AssertionError(f"Missing {kind}")
        try:
            expect("session.hello")
            emit("session.ready")
            epoch = expect("voice.configure")["epoch"]
            assert "autonomy.speech-status.v1" in socket.request.headers["X-Angela-Features"]
            emit("autonomy.supported", speech_status=True)
            expect("autonomy.ready")
            emit("autonomy.settings", **Settings().model_dump())
            expect("autonomy.presence", busy=False, audio_allowed=True)
            expect("autonomy.presence", busy=True)
            expect("autonomy.speech.status.request", other_interaction=False)
            emit("autonomy.speech.status", reason="system_dnd")
            updated = expect("autonomy.configure", daily_llm_budget=2, quiet_start=1395)
            emit("autonomy.settings", **updated)
            emit("autonomy.speech", id=ident, epoch=epoch)
            pcm = b"\x00\x10" * 16000
            emit("voice.playback.begin", rate=16000, epoch=epoch, length=len(pcm), mouth=[0.5]*25,
                 performance=dict(text="おかえりなさい。", emotion="neutral", intensity=0.3))
            for start in range(0, len(pcm), 8000):
                chunk = pcm[start:start + 8000]
                emit("voice.playback.chunk", epoch=epoch, offset=start, data=base64.b64encode(chunk).decode())
                expect("voice.playback.ack", offset=start + len(chunk))
            emit("voice.playback.end", epoch=epoch)
            emit("voice.playback.done", epoch=epoch, truncated=False)
            expect("autonomy.result", id=ident, status="started")
            expect("autonomy.result", id=ident, status="interrupted")
            expect("chat.send", text="テスト")
            # Already-queued packets from the cancelled performance cannot revive it.
            emit("voice.playback.begin", rate=16000, epoch=epoch, length=8000, mouth=[.5],
                 performance=dict(text="古い。", emotion="neutral", intensity=0.3))
            emit("avatar.state", state="thinking")
            emit("voice.playback.reset", epoch=epoch)
            emit("chat.reply", text="了解よ。")
            observed.wait(timeout=10)
        except Exception as exc:
            done.set_exception(exc)
        else:
            done.set_result(True)

    with serve(peer, "127.0.0.1", 0, compression=None, close_timeout=1) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            run = subprocess.run([*command, "--script", str(Path(__file__).with_name("godot_autonomy_speech.gd"))],
                                 env={**env, "ANGELA_DESKTOP_TOKEN":"test-autonomy-voice",
                                      "ANGELA_DESKTOP_PORT":str(server.socket.getsockname()[1])},
                                 capture_output=True, text=True, timeout=15)
            observed.set()
            if done.done():
                done.result()
            assert run.returncode == 0 and "interruption passed" in run.stdout, run.stderr
            assert "ERROR:" not in run.stderr
            done.result(timeout=2)
        finally:
            observed.set()
            server.shutdown()
            thread.join(timeout=3)


@pytest.mark.parametrize("backend", [
    "system", pytest.param("qwen-luna", marks=pytest.mark.skipif(
        os.getenv("ANGELA_TEST_LUNA_VOICE") != "1", reason="Requires installed Qwen/Luna models and runtimes")),
    pytest.param("stellar", marks=pytest.mark.skipif(
        os.getenv("ANGELA_TEST_VOICE_OUTPUT") != "stellar", reason="Requires installed Angela emotions_v1")),
])
def test_native_tts_completes_then_next_spoken_performance_can_be_interrupted(desktop_project, monkeypatch, backend):
    import asyncio
    from array import array
    from uuid import uuid4

    from websockets.exceptions import ConnectionClosed
    from websockets.asyncio.server import serve as serve_async

    from services.autonomy.speech import AutonomousSpeech
    from services.core.desktop_voice import DesktopVoice
    from services.core.event_bus import EventBus
    from services.voice import desktop_audio

    if backend == "system":
        try:
            desktop_audio._japanese_engine()
        except FileNotFoundError:
            pytest.skip("Requires the Open JTalk engine, dictionary and licensed voice")
    monkeypatch.setenv("ANGELA_TTS_BACKEND", backend)
    command, env = desktop_project

    async def exercise():
        settings = Settings().model_dump()
        second = "102030405060708090a0b0c0d0e0f001"
        outcomes, receipts, played = [], [], []
        timings = {}
        nonzero = 0

        async def serve_client(socket):
            nonlocal nonzero
            bus = EventBus()
            voice = DesktopVoice(bus, None, None)
            speaker = AutonomousSpeech(voice)
            statuses = []
            async def deliver(event):
                nonlocal nonzero
                if event["type"] == "autonomy.speech":
                    timings[event["payload"]["id"]] = {"dispatch":time.monotonic()}
                if event["type"] == "voice.playback.begin" and speaker.active_id in timings:
                    audio = event["payload"]
                    timings[speaker.active_id]["pcm_seconds"] = audio["length"] / (2 * audio["rate"])
                    if backend == "stellar":
                        assert audio["rate"] == 24000
                        assert audio["performance"]["emotion"] == ("excited" if speaker.active_id == second else "soft")
                if event["type"] == "voice.playback.chunk":
                    pcm = array("h")
                    pcm.frombytes(base64.b64decode(event["payload"]["data"]))
                    nonzero += sum(abs(value) > 250 for value in pcm)
                await socket.send(json.dumps(event))
            bus.subscribe(deliver)

            async def perform():
                outcomes.append(await speaker.speak(uuid4().hex, "check_in", emotion="soft" if backend == "stellar" else "neutral"))
                outcomes.append(await speaker.speak(second, "welcome_back", emotion="excited" if backend == "stellar" else "neutral"))

            task = None
            try:
                async for wire in socket:
                    event = json.loads(wire)
                    kind, data = event["type"], event["payload"]
                    if kind == "session.hello":
                        await bus.publish("session.ready")
                        await bus.publish("autonomy.supported")
                    elif kind == "autonomy.ready":
                        await bus.publish("autonomy.settings", **settings)
                    elif kind == "autonomy.configure":
                        settings.update(data)
                        await bus.publish("autonomy.settings", **settings)
                    elif kind == "autonomy.presence":
                        statuses.append(data["busy"])
                        if (not task and settings["daily_llm_budget"] == 2 and data["audio_allowed"]
                                and not data["busy"]):
                            task = asyncio.create_task(perform())
                        if task and data["busy"]:
                            await speaker.cancel()
                    elif kind.startswith("voice."):
                        await voice.handle(kind, data)
                        if kind == "voice.playback.started" and backend == "stellar":
                            detail = voice.diagnostics()["last_audio_played"]
                            played.append((detail["origin"], detail["style"], detail["seed"]))
                    elif kind == "autonomy.result":
                        receipts.append(data["status"])
                        timings[data["id"]][data["status"]] = time.monotonic()
                        speaker.result(data)
                    elif kind == "chat.send":
                        await speaker.cancel()
                        await bus.publish("avatar.state", state="thinking")
                        await bus.publish("chat.reply", text="了解よ。")
                        await bus.publish("speech.end")
                        await bus.publish("avatar.state", state="idle")
            except ConnectionClosed:
                pass
            finally:
                if task:
                    await asyncio.wait_for(task, timeout=3)
                await voice.close()

        async with serve_async(serve_client, "127.0.0.1", 0, compression=None) as server:
            child = await asyncio.create_subprocess_exec(
                *command, "--audio-driver", "Dummy", "--script", str(Path(__file__).with_name("godot_autonomy_speech.gd")),
                env={**env, "ANGELA_DESKTOP_TOKEN":"native-autonomy-voice", "ANGELA_TEST_PLAY_TO_END":"1",
                     "ANGELA_TEST_LONG_SPEECH":"1" if backend != "system" else "",
                     "ANGELA_DESKTOP_PORT":str(server.sockets[0].getsockname()[1])},
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            try:
                output, _ = await asyncio.wait_for(child.communicate(), 185 if backend != "system" else 25)
            finally:
                if child.returncode is None:
                    child.kill()
                    await child.wait()
        log = output.decode(errors="replace")
        assert child.returncode == 0 and "interruption passed" in log and "ERROR:" not in log, log
        assert outcomes == ["completed", "interrupted"], (outcomes, receipts, log)
        assert receipts == ["started", "completed", "started", "interrupted"], receipts
        if backend == "stellar":
            assert played[:2] == [("autonomous", "soft", 135), ("autonomous", "excited", 135)]
        assert nonzero > 2000
        first = next(iter(timings.values()))
        print(f"{backend}: speech dispatch to audible onset {first['started']-first['dispatch']:.3f}s,"
              f" PCM {first['pcm_seconds']:.3f}s, dispatch to completed receipt {first['completed']-first['dispatch']:.3f}s")

    asyncio.run(exercise())
