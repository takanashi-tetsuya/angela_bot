import asyncio
from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest

from packages.plugins.memory.src.sennmem.store import MemoryStore
from packages.protocol.contracts.screen_activity import ActivityObservation, RECALL_WINDOW
from services.autonomy.runtime import OWNER
from services.autonomy.store import AutonomyStore
from services.core.adapters.desktop import DesktopChat
from services.core.agent import DesktopSession
from services.core.plugin_manager import task_experience
from services.core.screen_recall import NO_OBSERVATION, is_recall_request
from services.perception.activity_memory import ObservationRecorder
from services.perception.vision import SensitiveScene
from services.perception.world import DesktopWorld, Detection, FULL
from tests.autonomy.test_runtime import prepare


EDITOR = Detection("code_editor", (.10,.10,.85,.90), .91, "syntax")


def test_independent_confirmation_and_post_opt_in_evidence():
    world = DesktopWorld()
    recorder = ObservationRecorder()
    for at in (10., 15., 20.):
        world.update([EDITOR], at, changed=(.2,.2,.5,.4))
    recorder.reset(22.)
    assert not recorder.observe(world, 23.)  # a model call that began before opt-in
    world.update([EDITOR], 30.)
    assert not recorder.observe(world, 30.)  # earlier sightings and edits do not count
    assert not recorder.observe(world, 65.)  # repeatedly polling a cached object
    world.update([], 66., region=(.91,.91,1.,1.))
    assert not recorder.observe(world, 66.)  # a different crop did not see the editor
    world.update([EDITOR], 70.)
    first, = recorder.observe(world, 70.)
    assert first == ActivityObservation("code_editor", 30., 70., 2, 0, .91)
    world.update([EDITOR], 77., changed=(.2,.2,.5,.4))
    changed, = recorder.observe(world, 77.)
    assert changed.changes == 1 and changed.samples == 3
    for at in (80.,87.,95.):
        world.update([EDITOR], at, changed=(.3,.4,.5,.5))
        assert not recorder.observe(world, at)
    recorder.reset(96.)
    for at in (99.,107.):
        world.update([replace(EDITOR, localized=False)], at)
        assert not recorder.observe(world, at)
    for at in (112.,120.):
        world.update([replace(EDITOR, confidence=.60)], at)
        assert not recorder.observe(world, at)


def test_only_four_local_episodes_in_existing_graph(tmp_path):
    now = 2000.
    store = AutonomyStore(tmp_path / "state.sqlite", clock=lambda: now)
    evidence = ActivityObservation("code_editor", 1970., 1990., 4, 2, .88)
    assert not store.remember_screen_activity(OWNER, evidence)
    assert not (tmp_path / "experience").exists()
    store.set_settings(OWNER, remember_screen_activity=True)
    assert store.remember_screen_activity(OWNER, evidence)
    assert not store.remember_screen_activity(OWNER, evidence)
    assert not store.remember_screen_activity(OWNER, replace(evidence, observed_at=1989.))
    for kind in ("document", "chart", "image"):
        assert store.remember_screen_activity(OWNER, replace(evidence, kind=kind, changes=0))
    assert store.recent_screen_activity(OWNER) == evidence
    assert store.recent_screen_activity("desktop:other") is None
    assert "code_editor" not in json.dumps(store.model_context(OWNER))
    assert all(row["kind"] == "settings.changed" for row in store.snapshot(OWNER)["recent_observations"])
    experience = task_experience(tmp_path / "experience", OWNER)
    with MemoryStore(experience._path) as graph:
        node, = graph.index_nodes()
        assert len(graph.hardlinks(node.id)) == len(graph.episodes()) == 4
        episode = next(item for item in graph.episodes() if item.id.endswith("code_editor"))
        assert "repeat_detection" in episode.source
        assert set(json.loads(episode.source_text)) == {"kind","samples","confidence","changes","first_seen","observed_at"}
    store.set_settings(OWNER, remember_screen_activity=False)
    assert not store.remember_screen_activity(OWNER, replace(evidence, kind="chart", observed_at=2000.))
    reopened = AutonomyStore(store.path, clock=lambda: now)
    assert reopened.recent_screen_activity(OWNER) == evidence
    now += RECALL_WINDOW + 1
    assert reopened.recent_screen_activity(OWNER) is None


def test_calendar_recall_survives_next_day_and_restart(tmp_path):
    from datetime import datetime
    from types import SimpleNamespace
    from services.core.screen_recall import is_recall_request, recall_activity

    now = datetime(2026, 11, 23, 10).timestamp()
    store = AutonomyStore(tmp_path / "state.sqlite", clock=lambda: now)
    store.set_settings(OWNER, remember_screen_activity=True)
    first = ActivityObservation("chart", now - 12, now, 3, 0, .91)
    assert store.remember_screen_activity(OWNER, first)
    now = datetime(2026, 11, 24, 11).timestamp()
    store = AutonomyStore(store.path, clock=lambda: now)
    assert store.remember_screen_activity(OWNER, replace(first, first_seen=now-12, observed_at=now))
    day = datetime(2026, 11, 23).date()
    assert store.screen_activity_on(OWNER, day) == [first]
    question = "你記得昨天我的螢幕上有什麼嗎？"
    assert is_recall_request(question) and not is_recall_request("我昨天看了什麼電影？")
    reply = asyncio.run(recall_activity(SimpleNamespace(store=store, clock=lambda:now), question))
    assert "11月23日" in reply and "グラフ" in reply


def test_real_capture_hook_to_desktop_chat_after_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("ANGELA_HOME", str(tmp_path))
    async def run():
        path = tmp_path / "state.sqlite"
        rt, bus, clock, _ = prepare(path)
        rt.screen.state = "active"
        portal = SimpleNamespace(state="active", region=FULL, display="TEST-SENSITIVE-TITLE")
        vision = SimpleNamespace(installed=True, detect=AsyncMock(return_value=[EDITOR]))
        pixels = np.zeros((32, 32, 3), np.uint8)
        async def frame(change=FULL):
            clock.now += 8
            await rt.screen._analyse(rt.screen.generation, portal, vision, pixels, change, clock(), 0.)

        async def chat(runtime, question):
            model = AsyncMock(side_effect=AssertionError("Local recall must not start the networked chat model"))
            desktop = DesktopSession(DesktopChat(model), None, bus)
            desktop.autonomy = runtime
            events = []
            async def capture(e):
                events.append(e)
            bus.subscribe(capture)
            await desktop._chat(question)
            assert not model.called and any(e["type"] == "speech.end" for e in events)
            return next(e["payload"]["text"] for e in events if e["type"] == "chat.reply")

        await frame()
        await frame((.2,.2,.4,.4))
        question = "你還記得我剛才在做什麼嗎？"
        assert await chat(rt, question) == NO_OBSERVATION
        await rt.control("autonomy.configure", dict(rt.settings, remember_screen_activity=True, daily_llm_budget=0))
        await frame()
        assert await chat(rt, question) == NO_OBSERVATION
        await frame((.2,.2,.4,.4))
        assert rt.store.recent_screen_activity(OWNER).changes == 1
        assert "コードエディター" in await chat(rt, question)
        vision.detect.side_effect = SensitiveScene("sensitive")
        await frame()
        assert not rt.exploration.world.objects
        await rt.close()
        reboot, _, reboot_clock, _ = prepare(path)
        reboot_clock.now = clock.now + 65
        reply = await chat(reboot, "さっき私が何をしていたか覚えてる？")
        assert "分ほど前" in reply and "その領域の表示が変わっていた" in reply
        await reboot.close()
        assert not any(b"TEST-SENSITIVE-TITLE" in file.read_bytes() for file in tmp_path.rglob("*") if file.is_file())
    asyncio.run(asyncio.wait_for(run(), 12.))


@pytest.mark.parametrize("question", ["你還記得我剛才在做什麼嗎？", "你记得刚才我在干嘛吗？", "さっき何してたか覚えてる？",
                                       "What was I doing just now?", "刚才我的屏幕上有什么？"])
def test_recall_requests(question):
    assert is_recall_request(question)


@pytest.mark.parametrize("question", ["你看看我在做什么", "我刚才说了什么？", "請翻譯「你還記得我剛才在做什麼嗎？」",
                                       "如果我問你剛才看到了什麼，你會怎麼說？", "昨日のニュースを教えて。"])
def test_unrelated_turn_does_not_recall(question):
    assert not is_recall_request(question)
