"""Accelerated replay uses the production director, scheduler, storage and event validator."""
import asyncio
from datetime import datetime, timezone
import random
from unittest.mock import AsyncMock

import pytest
from packages.protocol.events import validate_event
from services.autonomy.behavior import BEHAVIORS
from services.autonomy.runtime import DesktopAutonomy, OWNER
from services.core.desktop_voice import DesktopVoice
from services.core.event_bus import EventBus


class Clock:
    def __init__(self):
        self.now = datetime(2026, 11, 23, 12, tzinfo=timezone.utc).timestamp()

    def __call__(self):
        return self.now


def prepare(path):
    bus, seen, clock = EventBus(), [], Clock()
    async def renderer(event):
        seen.append(event)
    voice = DesktopVoice(bus, AsyncMock(), AsyncMock())
    runtime = DesktopAutonomy(path, bus, voice, clock=clock, rng=random.Random(42),
                              provider=AsyncMock(side_effect=AssertionError("unexpected inference")))
    bus.subscribe(renderer)
    bus.subscribe(runtime.observe)
    return runtime, bus, clock, seen


def test_settings_panel_reports_speech_policy_without_changing_presence(tmp_path):
    async def run():
        runtime, _, _, events = prepare(tmp_path/"state.sqlite")
        runtime.audio_allowed = True
        runtime.busy = True  # Opening the panel itself blocks actual playback.
        runtime.dnd = AsyncMock(return_value=True)
        async def reason(other_interaction=False):
            await runtime.control("autonomy.speech.status.request", {"other_interaction":other_interaction})
            assert runtime.busy and runtime.intent is None
            assert events[-1]["type"] == "autonomy.speech.status"
            return events[-1]["payload"]["reason"]
        assert await reason() == "system_dnd"
        assert await reason(True) == "busy"
        runtime.dnd.return_value = False
        runtime.settings.update(quiet_enabled=True, quiet_start=0, quiet_end=0)
        assert await reason() == "quiet_hours"
        runtime.settings["quiet_enabled"] = False
        assert await reason() == "ready"
        runtime.chat_busy = True
        assert await reason() == "busy"
        await runtime.close()
    asyncio.run(run())


async def replay(runtime, clock, seen, seconds):
    deadline = clock() + seconds
    performed = []
    while clock() < deadline:
        await runtime.tick()
        if runtime.active:
            event = next(e for e in reversed(seen) if e["type"] == "autonomy.perform")
            data = event["payload"]
            await runtime.control("autonomy.result", {"id":data["id"], "status":"started"})
            clock.now += data["duration"]
            await runtime.control("autonomy.result", {"id":data["id"], "status":"completed"})
            performed.append(data["action"])
        else:
            clock.now += runtime.delay()
        await asyncio.sleep(0)
    return performed


def test_accelerated_idle_replay_and_continuity(tmp_path):
    async def run():
        runtime, _, clock, events = prepare(tmp_path / "state.sqlite")
        await runtime.start(BEHAVIORS, background=False)
        await runtime.control("autonomy.configure", dict(runtime.settings, daily_llm_budget=0))
        await runtime.control("autonomy.presence", {"busy":False, "audio_allowed":False})
        actual = await replay(runtime, clock, events, 3600)
        assert set(actual) == set(BEHAVIORS)
        assert len(actual) < 180 and sum(a==b for a,b in zip(actual, actual[1:])) < len(actual)//6
        assert not any(e["type"] == "autonomy.speech" for e in events)
        state = runtime.store.snapshot(OWNER)
        assert state["last_reflection"]["source"] == "desktop.renderer"
        await runtime.close()
        after, _, _, _ = prepare(tmp_path / "state.sqlite")
        await after.start(BEHAVIORS, background=False)
        assert after.store.snapshot(OWNER)["current_goal"] == state["current_goal"]
        assert after.settings["daily_llm_budget"] == 0
        await after.close()
    asyncio.run(run())


def test_user_priority_receipt_forgery_and_disabled_mode(tmp_path):
    async def run():
        runtime, bus, clock, seen = prepare(tmp_path / "state.sqlite")
        await runtime.start(["observe"], background=False)
        await runtime.control("autonomy.presence", {"busy":False, "audio_allowed":True})
        clock.now += 5
        await runtime.tick()
        clock.now += 2
        await runtime.tick()
        action = runtime.active
        assert action
        await runtime.control("autonomy.result", {"id":action,"status":"completed"})
        assert runtime.active == action and not runtime.store.snapshot(OWNER)["last_reflection"]
        await runtime.control("autonomy.result", {"id":action,"status":"started"})
        await bus.publish("avatar.behavior", emotion="curious", activity="idle", attention="user",
                          intensity=0.6, gesture_intensity=0.)
        await runtime.user_interaction()
        await runtime.control("autonomy.result", {"id":action,"status":"completed"})
        assert not runtime.active and seen[-1]["type"] == "autonomy.cancel"
        assert not runtime.store.snapshot(OWNER)["last_reflection"]
        await runtime.control("autonomy.configure", dict(runtime.settings,enabled=False))
        assert not await replay(runtime, clock, seen, 3600)
        assert runtime.emotion == "curious"
        await runtime.close()
    asyncio.run(run())


@pytest.mark.parametrize("action", ["shell", "read_screen", "exec", "write_file", "tool.request"])
def test_autonomy_has_no_tool_capabilities(action):
    with pytest.raises(ValueError):
        validate_event({"type":"autonomy.perform", "payload":{"id":"0"*32, "action":action,
            "target":"desktop", "priority":100, "duration":5, "interruptible":False}})
