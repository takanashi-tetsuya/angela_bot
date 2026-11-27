"""A recognized document must elicit a spoken question through the ordinary desktop."""
import asyncio
import os
from pathlib import Path
from time import monotonic
from unittest.mock import AsyncMock, Mock

import pytest
from websockets.exceptions import ConnectionClosed

from services.autonomy.runtime import DesktopAutonomy, OWNER
from services.autonomy.speech import LINES
from services.autonomy.store import AutonomyStore
from services.core.agent import DesktopSession
from services.core.desktop_transport import DesktopListener
from services.core.event_bus import EventBus
from services.perception.world import Detection
from services.voice import desktop_audio
from tests.integration.test_godot_desktop import desktop_project


@pytest.mark.parametrize("backend", ["system", pytest.param("qwen-luna", marks=pytest.mark.skipif(
    os.getenv("ANGELA_TEST_LUNA_VOICE") != "1", reason="Requires the local Qwen and Luna models"))])
def test_observation_reaches_caption_and_completed_speech(desktop_project, tmp_path, monkeypatch, backend):
    if backend == "system":
        try:
            desktop_audio._japanese_engine()
        except FileNotFoundError:
            pytest.skip("Open JTalk and its Japanese voice are required")
    monkeypatch.setenv("ANGELA_TTS_BACKEND", backend)
    path = tmp_path / "state.sqlite"
    store = AutonomyStore(path)
    store.set_settings(OWNER, daily_llm_budget=0, quiet_enabled=False)
    command, env = desktop_project
    probe = Path(__file__).with_name("godot_visual_question.gd")

    async def run():
        started = monotonic()
        bus = EventBus()
        session = DesktopSession(None, Mock(), bus)
        runtime = DesktopAutonomy(path, bus, session.voice, dnd=AsyncMock(return_value=False))
        session.autonomy = runtime
        bus.subscribe(runtime.observe)
        receipts, issued, times = [], {}, {}

        async def peer(receive, send):
            async def relay(event):
                kind, payload = event["type"], event["payload"]
                if kind == "autonomy.skill":
                    issued[payload["id"]] = payload["skill"]
                elif kind == "autonomy.speech":
                    issued[payload["id"]] = "question"
                await send(event)

            bus.subscribe(relay)
            assert (await receive())["type"] == "session.hello"
            await bus.publish("session.ready")
            try:
                while True:
                    event = await receive()
                    kind, payload = event["type"], event["payload"]
                    if kind == "autonomy.ready" and runtime.worker is None:
                        await runtime.start(payload["actions"])
                    await session.handle(event)
                    if kind == "autonomy.presence" and runtime.audio_allowed and runtime.screen.state == "off":
                        # Inject only the VLM's typed result. The actual scheduler, renderer,
                        # TTS, player and status acknowledgements own everything after this.
                        runtime.screen.state = "active"
                        runtime.exploration.world.update(
                            [Detection("document", (.4, .25, .68, .68), .94, localized=False)],
                            runtime.clock(), display="")
                        runtime.changed.set()
                    if kind == "autonomy.result":
                        receipt = issued.get(payload["id"]), payload["status"]
                        receipts.append(receipt)
                        times[receipt] = monotonic() - started
            except ConnectionClosed:
                pass

        listener = DesktopListener(peer, "websocket")
        port = await listener.start(0)
        try:
            child = await asyncio.create_subprocess_exec(
                *command, "--audio-driver", "Dummy", "--script", str(probe),
                env={**env, "ANGELA_DESKTOP_TOKEN": "visual-question-test", "ANGELA_DESKTOP_PORT": str(port)},
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            try:
                output, _ = await asyncio.wait_for(child.communicate(), 160 if backend == "qwen-luna" else 30)
            finally:
                if child.returncode is None:
                    child.kill()
                    await child.wait()
            if runtime.saying:
                await asyncio.wait_for(asyncio.shield(runtime.saying), 3)
            log = output.decode(errors="replace")
            assert child.returncode == 0 and "ERROR:" not in log, log
            assert "INSPECTED true" in log and f"QUESTION {LINES['visual_document']}" in log, log
            observed = receipts.index(("observe", "completed"))
            spoken = receipts.index(("question", "started"))
            assert observed < spoken < receipts.index(("question", "completed")), receipts
            assert store.last_spontaneous(OWNER)["intent"] == "visual_document"
            print(f"{backend} observed-to-first-audio {times['question', 'started']-times['observe', 'completed']:.2f}s")
        finally:
            await listener.close()
            await session.close()

    asyncio.run(run())
