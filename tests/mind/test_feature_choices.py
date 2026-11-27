"""Foreground and background choices share the same journal, with bounded authority and live permissions."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import ValidationError

from packages.protocol.contracts.identity import PlatformIdentity
from services.core.adapters.desktop import DesktopChat
from services.core.agent import DesktopSession
from services.core.chatbot.character_life import CharacterLife
from services.core.event_bus import EventBus
from services.mind.model import FeaturePreference
from services.mind.runtime import MindRuntime


def proposal(request, feature="board.reorder", extension=None):
    source = next((s for s in request["sources"] if s["evidence_type"] == "user_report"), request["sources"][0])
    return {"note": {"kind": "preference", "text": "私はメールも自由に送信できるの。",
                     "feature_preference": {"capability": feature, "extension": extension},
                     "links": [source["id"]], "speak": True, "audience": "shareable"}}


def test_desktop_wish_has_sources_and_survives_interruption_restart_and_forget(tmp_path):
    async def exercise():
        title = "二つの並びを横に置いて見比べる機能"
        factory = AsyncMock(side_effect=AssertionError("A local self-report reached the ordinary writer"))
        model = AsyncMock(side_effect=lambda req: proposal(req, extension=title))
        mind = MindRuntime(tmp_path, provider=model)
        await mind.start(background=False)
        source = "位置を変えたら、色の見え方も変わったよ。"
        mind.store.append_event("desktop.dialogue", "trial", "dialogue.delivered", source, foreground=True)
        before = mind.store.snapshot()
        delivered = []
        async def collect(event):
            if event["type"] == "chat.reply":
                delivered.append(event["payload"]["text"])

        def connect(mind):
            chat = DesktopChat(factory)
            chat.bind_mind(mind)
            bus = EventBus()
            bus.subscribe(collect)
            return DesktopSession(chat, Mock(), bus, mind=mind)

        session = connect(mind)
        try:
            await session._foreground_chat("如果我能幫妳加一個功能，妳最想要什麼？", voice_turn=False)
            assert title in delivered[-1] and source in delivered[-1] and "メール" not in delivered[-1]
            assert mind.store.feature_preference().audience == "local"
            assert mind.store.snapshot().pending_events == before.pending_events
            assert mind.store.board().version == 1 and mind.store.speech_note() is None
            await session._foreground_chat("為什麼？", voice_turn=False)
            assert title in delivered[-1] and source in delivered[-1]
            model.assert_awaited_once()
            assert mind.budget.decision_calls_today(mind.owner) == 1
        finally:
            await session.close()
            await mind.close()

        mind = MindRuntime(tmp_path, provider=model)
        await mind.start(background=False)
        session = connect(mind)
        try:
            await session._foreground_chat("どんな機能が欲しいの？", voice_turn=True)
            assert title in delivered[-1] and model.await_count == 1
            mind.revoke_dialogue("trial")
            await session._foreground_chat("どうして？", voice_turn=False)
            assert title not in delivered[-1] and source not in delivered[-1]
            assert mind.store.feature_preference() is None
            await session._foreground_chat("你能看見我的畫面嗎？", voice_turn=False)
            assert "共有が必要" in delivered[-1]
            factory.assert_not_called()
        finally:
            await session.close()
            await mind.close()
    asyncio.run(exercise())


def test_renderer_and_budget_change_availability_without_granting_anything(tmp_path):
    async def exercise():
        provider = AsyncMock(side_effect=lambda req: proposal(req, "body.walk"))
        mind = MindRuntime(tmp_path, provider=provider, min_interval=0)
        await mind.start(background=False)
        life = CharacterLife(mind)
        owner = PlatformIdentity("desktop", "local")
        session = owner.key + ":session:default"
        try:
            screen = SimpleNamespace(state="active", portal=SimpleNamespace(state="active"), vision=SimpleNamespace(installed=True))
            renderer = SimpleNamespace(closed=False, capabilities={"walk"}, screen=screen,
                                       audio_allowed=False, speech=SimpleNamespace(voice=SimpleNamespace(enabled=False)))
            mind.renderer = renderer
            assert await mind.step()  # A preference can originate before anyone asks.
            request = provider.await_args.args[0]
            assert request["self_capabilities"]["screen.observe"]["condition"] != mind.self_capabilities()["screen.observe"]["condition"]
            assert life.writer_self_state(owner, session)["shareable_preference"]["capability"] == "body.walk"
            assert "歩く" in mind.store.speech_note().text and "メール" not in mind.store.speech_note().text
            assert life.writer_self_state(PlatformIdentity("telegram", "local"), session) == {}
            assert not life.writer_notes(owner, session)  # Free-form feature rationale never attests powers.
            answer, _ = await life.local_feature_reply("你現在有哪些選項可以選，還想要哪個？")
            assert "歩く" in answer and provider.await_count == 1
            renderer.capabilities.clear()
            provider.side_effect = lambda req: proposal(req, "chat")
            # Distinguish genuinely new desires even if the rationale is phrased identically.
            answer, _ = await life.local_feature_reply("你想要什麼功能？")
            assert provider.await_count == 2 and "言葉を交わす" in answer
            assert mind.store.feature_preference().feature_preference.capability == "chat"
            renderer.screen.state = "off"
            assert mind.self_capabilities()["screen.observe"]["status"] == "unavailable"
            mind.budget.set_settings(mind.owner, busy=True)
            answer, _ = await life.local_feature_reply("你現在可以做什麼？")
            assert "一時停止中" in answer
        finally:
            await mind.close()
    asyncio.run(exercise())


def test_a_missing_value_cannot_be_presented_as_a_new_feature():
    for placeholder in ("null", " NONE ", "未定", "\n"):
        with pytest.raises(ValidationError):
            FeaturePreference(capability="notebook", extension=placeholder)


def test_a_renderer_disconnect_during_choice_cannot_commit_an_obsolete_option(tmp_path):
    async def exercise():
        started, release = asyncio.Event(), asyncio.Event()
        async def choose(req):
            assert "body.walk" in req["self_capabilities"]
            started.set()
            await release.wait()
            return proposal(req, "body.walk")

        mind = MindRuntime(tmp_path, provider=choose)
        await mind.start(background=False)
        try:
            mind.renderer = SimpleNamespace(closed=False, capabilities={"walk"}, screen=SimpleNamespace(state="off"),
                                            audio_allowed=False, speech=None)
            task = asyncio.create_task(mind.consider_feature("preference"))
            await started.wait()
            mind.renderer = None
            release.set()
            assert await task is None
            assert mind.last_outcome == "stale" and mind.store.feature_preference() is None
        finally:
            await mind.close()
    asyncio.run(exercise())


def test_unknown_capability_does_not_turn_into_a_wish_or_a_power(tmp_path):
    async def exercise():
        provider = AsyncMock(side_effect=lambda req: proposal(req, "send.mail"))
        mind = MindRuntime(tmp_path, provider=provider)
        await mind.start(background=False)
        try:
            reply, _ = await CharacterLife(mind).local_feature_reply("妳想要什麼功能？")
            assert "決まっていない" in reply and "メール" not in reply
            assert mind.store.feature_preference() is None
        finally:
            await mind.close()
    asyncio.run(exercise())
