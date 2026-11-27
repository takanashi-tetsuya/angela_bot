import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from io import BytesIO
from uuid import uuid4
import wave

from services.autonomy.speech import AutonomousSpeech, SpeechPolicy, system_do_not_disturb
from services.core.desktop_voice import DesktopVoice
from services.core.event_bus import EventBus
from services.voice import desktop_audio

SETTINGS = dict(enabled=True, silent=False, busy=False, quiet_enabled=True, quiet_start=1320,
                quiet_end=480, speech_interval_minutes=45, daily_llm_budget=4)
NOON = datetime(2026, 1, 3, 12, tzinfo=timezone(timedelta(hours=9)))


def test_policy_checks_local_quiet_and_reserves_once_across_restarts(tmp_path):
    path = tmp_path / "speech.sqlite"
    first, second = SpeechPolicy(path), SpeechPolicy(path)

    def request(policy, *, token="offered", now=NOON, intent="check_in", settings=SETTINGS, **overrides):
        args = dict(importance=.8, busy=False, audio_allowed=True, system_dnd=False, now=now)
        args.update(overrides)
        return policy.reserve(token, intent, settings, **args)[0]

    assert not request(first, system_dnd=True)
    assert not request(first, system_dnd=None)
    assert not request(first, audio_allowed=False)
    assert not request(first, busy=True)
    assert not request(first, importance=.3)
    assert not request(first, intent="other")
    assert not request(first, settings=dict(SETTINGS, enabled=False))
    assert not request(first, settings=dict(SETTINGS, busy=True))
    assert not request(first, settings=dict(SETTINGS, silent=True))
    assert not request(first, now=NOON.replace(hour=22))
    assert not request(first, now=NOON.replace(hour=7, minute=59))
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(request, (first, second))) == [False, True]
    assert not second.heard("other", NOON.timestamp())
    second.release("offered")  # The attempt ended before the player heard it.
    assert request(first, token="crashed")
    later = NOON + timedelta(seconds=SpeechPolicy.LEASE_SECONDS)
    assert request(second, token="audible", now=later)
    first.release("crashed")  # A stale owner's cleanup cannot release a new lease.
    assert not request(first, now=later)
    assert second.heard("audible", later.timestamp())
    assert not second.heard("audible", later.timestamp() + 5)
    assert not request(SpeechPolicy(path), now=NOON + timedelta(minutes=44))
    assert request(second, now=later + timedelta(minutes=45))


def test_dnd_service_unavailable_is_unknown(monkeypatch):
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    assert asyncio.run(system_do_not_disturb()) is None


def test_real_pcm_delivery_requires_actual_playback_receipt(monkeypatch):
    monkeypatch.setenv("ANGELA_TTS_BACKEND", "system")
    async def exercise():
        bus = EventBus()
        voice = DesktopVoice(bus, None, None)
        await voice.handle("voice.configure", {"epoch":1, "enabled":True})
        speaker = AutonomousSpeech(voice)
        events = []
        delivered = asyncio.Event()
        run_id = uuid4().hex

        async def synth(text, *, japanese, emotion, intensity, **kwargs):
            assert japanese and text == "おかえりなさい。"
            assert (emotion, intensity) == ("soft", 0.65)
            data = BytesIO()
            with wave.open(data, "wb") as output:
                output.setparams((1, 2, 16000, 0, "NONE", ""))
                output.writeframes(b"\x01\x02" * 1600)
            return data.getvalue()

        async def client(event):
            events.append(event["type"])
            if event["type"] == "voice.playback.begin":
                assert event["payload"]["performance"] == {"text":"おかえりなさい。", "emotion":"soft", "intensity":0.65}
            if event["type"] == "voice.playback.chunk":
                await voice.handle("voice.playback.ack", {"epoch":1, "offset":3200})
            if event["type"] == "voice.playback.done":
                delivered.set()

        monkeypatch.setattr(desktop_audio, "synthesize_segment", synth)
        bus.subscribe(client)
        say = asyncio.create_task(speaker.speak(run_id, "welcome_back", emotion="soft", intensity=0.65))
        await asyncio.wait_for(delivered.wait(), 2)
        assert not say.done() and not speaker.result({"id":uuid4().hex, "status":"completed"})
        assert speaker.result({"id":run_id, "status":"completed"}) and not say.done()
        assert speaker.result({"id":run_id, "status":"started"}) and not say.done()
        assert speaker.result({"id":run_id, "status":"completed"})
        assert await say == "completed"
        assert events == ["autonomy.speech", "voice.playback.begin", "voice.playback.chunk",
                          "voice.playback.end", "voice.playback.done"]
        assert speaker.active_id is None

    asyncio.run(exercise())


def test_user_interruption_cancels_inference_and_does_not_open_microphone(monkeypatch):
    monkeypatch.setenv("ANGELA_TTS_BACKEND", "system")
    async def exercise():
        voice = DesktopVoice(EventBus(), None, None)
        speaker = AutonomousSpeech(voice)
        run_id = uuid4().hex
        assert await speaker.speak(run_id, "check_in") == "unavailable"
        await voice.handle("voice.configure", {"epoch":1, "enabled":True})
        active, stopped = asyncio.Event(), asyncio.Event()

        async def delayed(*args, **kwargs):
            active.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        monkeypatch.setattr(desktop_audio, "synthesize_segment", delayed)
        task = asyncio.create_task(speaker.speak(run_id, "check_in"))
        await asyncio.wait_for(active.wait(), 2)
        await speaker.cancel()
        assert await task == "interrupted" and stopped.is_set()
        assert not voice.capturing

        async def failed(*args, **kwargs):
            raise desktop_audio.SynthesisError("test TTS failure")

        monkeypatch.setattr(desktop_audio, "synthesize_segment", failed)
        assert await speaker.speak(uuid4().hex, "task_completed") == "failed"
        assert speaker.active_id is None
    asyncio.run(exercise())


def test_runtime_stops_audible_performance_when_dnd_turns_on(tmp_path, monkeypatch):
    monkeypatch.setenv("ANGELA_TTS_BACKEND", "system")
    """Advance the production speech watchdog across an actual permission change."""
    from unittest.mock import AsyncMock
    from services.autonomy.runtime import DesktopAutonomy

    async def exercise():
        bus = EventBus()
        voice = DesktopVoice(bus, None, None)
        dnd = AsyncMock(return_value=False)
        now = datetime.now().astimezone().replace(hour=12, minute=0, second=0, microsecond=0).timestamp()
        runtime = DesktopAutonomy(tmp_path / "runtime.sqlite", bus, voice, clock=lambda: now, dnd=dnd)
        started, stop = asyncio.Event(), asyncio.Event()
        ids = []

        async def render(event):
            kind, payload = event["type"], event["payload"]
            if kind == "autonomy.speech":
                ids.append(payload["id"])
            elif kind == "voice.playback.chunk":
                await voice.handle("voice.playback.ack", {"epoch":1, "offset":640})
            elif kind == "voice.playback.done":
                await runtime.control("autonomy.result", {"id":ids[-1], "status":"started"})
                started.set()  # Withhold the player's final drain receipt.
            elif kind == "autonomy.cancel" and payload["id"] in ids:
                stop.set()

        async def synth(*args, **kwargs):
            data = BytesIO()
            with wave.open(data, "wb") as wav:
                wav.setparams((1, 2, 16000, 0, "NONE", ""))
                wav.writeframes(b"\x40\x01" * 320)
            return data.getvalue()

        from unittest.mock import patch
        bus.subscribe(render)
        bus.subscribe(runtime.observe)
        await voice.handle("voice.configure", {"epoch":1, "enabled":True})
        await runtime.start([], background=False)
        settings = dict(runtime.settings, daily_llm_budget=0)
        await runtime.control("autonomy.configure", settings)
        await runtime.control("autonomy.presence", {"busy":False, "audio_allowed":True})
        try:
            with patch.object(desktop_audio, "synthesize_segment", synth):
                await bus.publish("agent.task_completed", task_id="a"*32, message="", sequence=1, notify=True)
                await runtime.tick()
                await asyncio.wait_for(started.wait(), 2)
                job = runtime.saying
                # Quiet hours are armed for tonight. Updating the unrelated LLM
                # budget at noon must not cut off currently permitted speech.
                await runtime.control("autonomy.configure", dict(settings, daily_llm_budget=1))
                assert not stop.is_set()
                await runtime.tick()
                assert not stop.is_set() and runtime.delay() <= 2.01
                dnd.return_value = True
                now += 2.01
                await runtime.tick()
                await asyncio.wait_for(stop.wait(), .5)
                await asyncio.gather(job, return_exceptions=True)
                reports = [row["data"] for row in runtime.store.snapshot()["recent_observations"]
                           if row["kind"] == "speech.result"]
                assert [row["status"] for row in reports] == ["interrupted"]
        finally:
            await runtime.close()
            await voice.close()

    asyncio.run(exercise())


def test_inspected_page_retries_until_heard_and_drops_a_stale_target(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from services.autonomy.runtime import DesktopAutonomy
    from services.autonomy.speech import LINES
    from services.perception.world import Detection

    monkeypatch.setenv("ANGELA_TTS_BACKEND", "system")

    async def exercise():
        now = NOON.timestamp()
        dnd = AsyncMock(return_value=True)
        bus = EventBus()
        voice = DesktopVoice(bus, None, None)
        runtime = DesktopAutonomy(tmp_path / "state.sqlite", bus, voice, clock=lambda: now, dnd=dnd)
        captions = []
        synth_started, synth_ready = asyncio.Event(), asyncio.Event()
        first_chunk, cancelled = asyncio.Event(), asyncio.Event()
        hold_chunk = False
        attempts = 0

        async def synth(text, **options):
            nonlocal attempts
            assert options["japanese"] and text in (LINES["visual_document"], LINES["visual_image"])
            attempts += 1
            if attempts == 1:
                raise desktop_audio.SynthesisError("offline")
            synth_started.set()
            await synth_ready.wait()
            data = BytesIO()
            with wave.open(data, "wb") as output:
                output.setparams((1, 2, 16000, 0, "NONE", ""))
                output.writeframes(b"\x01\x02" * 320)
            return data.getvalue()

        async def player(event):
            kind, payload = event["type"], event["payload"]
            if kind == "voice.playback.begin":
                captions.append(payload["performance"]["text"])
            elif kind == "voice.playback.chunk":
                if hold_chunk:
                    first_chunk.set()
                    await asyncio.Future()  # A queued chunk has not reached audible playback.
                await voice.handle("voice.playback.ack", {"epoch":1, "offset":640})
                await runtime.control("autonomy.result", {"id":runtime.speech.active_id, "status":"started"})
            elif kind == "voice.playback.done":
                await runtime.control("autonomy.result", {"id":runtime.speech.active_id, "status":"completed"})
            elif kind == "autonomy.cancel" and hold_chunk:
                cancelled.set()
                # Ignore an out-of-order receipt after consent has been revoked.
                await runtime.control("autonomy.result", {"id":payload["id"], "status":"started"})

        async def inspect(kind):
            runtime.exploration.world.update([Detection(kind, (.15,.2,.5,.6), .95)], now, display="fixture")
            await runtime.tick()
            action = runtime.exploration.active
            assert action and action["skill"] == "observe"
            for status in ("started", "completed"):
                await runtime.control("autonomy.result", {"id":action["id"], "status":status})
            return next(iter(runtime.exploration.world.objects.values()))

        async def dispatch():
            await runtime.tick()
            await asyncio.wait_for(runtime.saying, 2)

        monkeypatch.setattr(desktop_audio, "synthesize_segment", synth)
        bus.subscribe(player)
        await voice.handle("voice.configure", {"epoch":1, "enabled":True})
        await runtime.start([], background=False)
        await runtime.control("autonomy.configure", dict(runtime.settings, quiet_enabled=False, daily_llm_budget=0))
        await runtime.control("autonomy.presence", {"busy":False, "audio_allowed":True})
        runtime.screen.state = "active"
        runtime.exploration.skills = {"observe"}
        now += 7  # Let the settings dialog's interaction hold expire.
        try:
            page = await inspect("document")
            assert (await runtime._local_screen_request("status"))["speech_gate"] == "system_dnd"
            await dispatch()
            assert not page.asked and not captions and attempts == 0
            dnd.return_value = False
            now += 31
            await dispatch()
            assert not page.asked and attempts == 1
            assert (await runtime._local_screen_request("status"))["speech_gate"] == "ready"
            now += 31
            await runtime.tick()
            await asyncio.wait_for(synth_started.wait(), 2)
            assert not page.asked
            runtime.exploration.world.update([Detection("chart", (.65,.15,.95,.55), .98)], now,
                                             display="fixture", region=(.6,0.,1.,1.))
            await runtime.tick()
            assert runtime.exploration.target is None  # Keep the inspected page in focus during synthesis.
            synth_ready.set()
            await asyncio.wait_for(runtime.saying, 2)
            assert page.asked and captions == [LINES["visual_document"]]
            assert runtime.last_spontaneous_speech["text"] == captions[0]
            assert (await runtime._local_screen_request("status"))["speech_gate"] == "cooldown"

            now += 3600
            runtime.exploration.world.clear()
            synth_ready.clear()
            synth_started.clear()
            image = await inspect("image")
            await runtime.tick()
            await asyncio.wait_for(synth_started.wait(), 2)
            runtime.exploration.world.clear()  # Window closed during slow synthesis.
            synth_ready.set()
            await asyncio.wait_for(runtime.saying, 2)
            assert not image.asked and captions == [LINES["visual_document"]]
            assert (await runtime._local_screen_request("status"))["speech_gate"] == "ready"
            image_outcomes = [row["data"]["status"] for row in runtime.store.snapshot()["recent_observations"]
                              if row["kind"] == "speech.result" and row["data"]["intent"] == "visual_image"]
            assert image_outcomes == ["target_changed"]

            image = await inspect("image")
            hold_chunk = True
            await runtime.tick()
            await asyncio.wait_for(first_chunk.wait(), 2)
            await runtime.screen.stop()
            assert cancelled.is_set() and runtime.saying is None and runtime.speech.active_id is None
            assert not image.asked and runtime.last_spontaneous_speech["text"] == LINES["visual_document"]
            assert (await runtime._local_screen_request("status"))["speech_gate"] == "ready"
        finally:
            await runtime.close()
            await voice.close()
    asyncio.run(exercise())
