import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from packages.protocol.contracts.identity import PlatformIdentity
from services.autonomy.cognition import Cognition
from services.autonomy.store import AutonomyStore
from services.core.chatbot.character_life import CharacterLife
from services.core.chatbot.chat_service import ConversationCoordinator
from services.core.chatbot.conversation import ConversationSessionBuffer
from services.core.chatbot.llm.engine import GenerationText
from services.core.chatbot.web_terms import TurnNeeds
from services.mind.model import ActionIntent, NoteDraft, ThoughtDraft
from services.mind.runtime import MindRuntime


OWNER = PlatformIdentity("desktop", "local")
SESSION = OWNER.key + ":session:default"


def test_busy_fences_model_and_pending_effect_across_restart(tmp_path):
    async def run():
        provider = AsyncMock(return_value={"revisit_after": 120})
        runtime = MindRuntime(tmp_path, provider=provider)
        await runtime.start(background=False)
        snapshot = runtime.store.snapshot()
        edit = ThoughtDraft(note=NoteDraft(text="海から並べてみたい。", links=[snapshot.board.event_id]),
                            intent=ActionIntent(version=1, order=["sea", "moon", "forest"]))
        assert runtime.store.commit(snapshot, edit)
        runtime.budget.set_settings(OWNER.key, busy=True)
        await runtime.close()

        runtime = MindRuntime(tmp_path, provider=provider)
        await runtime.start(background=False)
        try:
            assert not await runtime.step()
            assert runtime.last_outcome == "busy" and runtime.store.board().version == 1
            assert runtime.budget.reserve(OWNER.key, 1, 0, require_signals=False) is None
            assert runtime.budget.decision_calls_today(OWNER.key) == 0
            provider.assert_not_awaited()
            runtime.settings_changed(runtime.budget.set_settings(OWNER.key, busy=False))
            await runtime.step()
            assert runtime.store.board().version == 2
        finally:
            await runtime.close()

    asyncio.run(run())


def test_busy_cancels_inflight_model_even_if_resumed_before_it_returns(tmp_path):
    async def run():
        started = asyncio.Event()

        async def provider(request):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return {"note": {"text": "波を見たい。", "links": [request["board"]["source"]]}}

        runtime = MindRuntime(tmp_path, provider=provider)
        await runtime.start(background=False)
        try:
            job = asyncio.create_task(runtime.step())
            await asyncio.wait_for(started.wait(), 1)
            runtime.settings_changed(runtime.budget.set_settings(OWNER.key, busy=True))
            runtime.settings_changed(runtime.budget.set_settings(OWNER.key, busy=False))
            assert not await job and runtime.last_outcome == "interrupted"
            assert not runtime.store.snapshot().notes
        finally:
            await runtime.close()

    asyncio.run(run())


@pytest.mark.parametrize("background", ["mind", "renderer", "vision"])
def test_foreground_choice_immediately_after_background_interruption(tmp_path, background):
    async def run():
        started = asyncio.Event()

        async def model(request):
            if request.get("feature_question"):
                return {"note": {"text": "次は海の色を見比べたい。",
                                 "links": [request["board"]["source"]],
                                 "feature_preference": {"capability": "board.reorder"}}}
            started.set()
            await asyncio.Event().wait()

        runtime = MindRuntime(tmp_path, provider=model, clock=lambda: 1000.)
        await runtime.start(background=False)
        cognition = Cognition(runtime.budget, OWNER.key, model, clock=runtime.clock, min_interval=0)
        try:
            if background == "mind":
                job = asyncio.create_task(runtime.step())
            else:
                visual = background == "vision"
                signal = "screen.changed" if visual else "task_completed"
                cognition.offer(signal)
                job = asyncio.create_task(cognition.decide(["observe"], visual_only=visual,
                                          visual_reasoning=SimpleNamespace(deliberate=model) if visual else None))
            await asyncio.wait_for(started.wait(), 1)
            runtime.enter_foreground("desktop")
            if background != "mind":
                job.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await job
            note = await runtime.consider_feature("preference")
            if background == "mind":
                assert not await job
            assert note and note.feature_preference.capability == "board.reorder"
            assert runtime.budget.decision_calls_today(OWNER.key) == 2
            if background != "mind":
                pending = runtime.budget.reserve(OWNER.key, 4, 0)
                assert [row["kind"] for row in pending[1]] == [signal]
                runtime.budget.settle(OWNER.key, pending, success=None, retry_delay=30)
        finally:
            await cognition.close()
            await runtime.close()

    asyncio.run(run())


def test_writer_recalls_only_verified_live_speech_after_focus_change_and_restart(tmp_path):
    async def run():
        clock = [1000.]
        runtime = MindRuntime(tmp_path, clock=lambda: clock[0])
        await runtime.start(background=False)
        line = "海の色をもっと眺めていたいわ。"
        store = runtime.store
        source = store.append_event("shared.art", "ocean", "observation", "sea", audience="shareable")
        assert store.commit(store.snapshot(), ThoughtDraft(
            note=NoteDraft(text=line, links=[source], audience="shareable", speak=True)))
        assert store.claim_speech(store.speech_note().id, "audio1")
        assert store.recent_shared_speech() is None
        assert not store.record_execution_result("wrong-id", "speak", "completed", channel="speech")
        assert store.record_execution_result("audio1", "speak", "completed", channel="speech")
        runtime.budget.log_event(OWNER.key, "speech.result",
                                 data={"intent": "mind_share", "id": "audio1", "status": "completed"})
        # Later thoughts have independent sources. The spoken line leaves the writer's two-note window.
        for text in ("森の音も気になるの。", "静かな森を思い描いているわ。"):
            clock[0] += 1
            snap = store.snapshot()
            snap = snap.model_copy(update={"events": [event for event in snap.events if event.id == snap.board.event_id],
                                           "notes": []})
            assert store.commit(snap, ThoughtDraft(note=NoteDraft(text=text, links=[snap.board.event_id],
                                                                  audience="shareable")))
        await runtime.close()
        runtime = MindRuntime(tmp_path, clock=lambda: clock[0])
        await runtime.start(background=False)
        try:
            life = CharacterLife(runtime)
            assert line not in life.writer_notes(OWNER, SESSION)
            assert life.writer_previous_speech(PlatformIdentity("matrix", "local"), SESSION) is None
            assert life.writer_previous_speech(OWNER, "desktop:local:group") is None
            calls = []

            def respond(**kwargs):
                calls.append([m.content for m in kwargs["messages"]])
                return GenerationText("うん、そう思うわ。", finish_reason="stop")

            host = ConversationCoordinator(chat_engine=SimpleNamespace(generate_response=AsyncMock(side_effect=respond)),
                                           memory_system=Mock(), system_prompt_factory=lambda _: "system",
                                           sessions=ConversationSessionBuffer())
            turn = dict(identity=OWNER, conversation_key=SESSION, text="さっき何て言ったの？",
                        turn_needs=TurnNeeds(terms=(), memory_scope="none", social_plan=False),
                        defer_commit=True, character_life=life)
            await host.handle(**turn)
            assert json.loads(calls[-1][-2])["last_confirmed_spoken_line"] == line
            assert not host.sessions.get(SESSION)
            assert line not in str(AutonomyStore(runtime.budget.path).last_spontaneous(OWNER.key))
            clock[0] += 601
            assert life.writer_previous_speech(OWNER, SESSION) is None
            clock[0] -= 601
            runtime.store.revoke("shared.art", "ocean")
            await host.handle(**turn)
            assert line not in str(calls[-1])
            assert life.writer_previous_speech(OWNER, SESSION) is None
        finally:
            await runtime.close()

    asyncio.run(run())
