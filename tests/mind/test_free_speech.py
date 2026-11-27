import asyncio
from unittest.mock import AsyncMock

import pytest

from services.autonomy.runtime import DesktopAutonomy, OWNER
from services.core.desktop_voice import DesktopVoice
from services.core.event_bus import EventBus
from services.mind.deliberation import build_context, read_proposal
from services.mind.model import ThoughtDraft
from services.mind.store import MindStore
from services.mind.runtime import MindRuntime
from services.perception.world import Detection


def show_document(body, now):
    body.screen.state = "active"
    body.exploration.world.update([Detection("document", (.1, .2, .5, .6), .95)], now, display="test")
    document = next(iter(body.exploration.world.objects.values()))
    document.observed_at = now
    assert body.exploration.initiative().intent == "visual_document"


def test_new_words_on_an_old_thought_and_withdrawal_before_playback(tmp_path):
    store = MindStore(tmp_path / "mind.sqlite", clock=lambda: 3000.)
    note = "しばらく星座の名前について考えている。"
    first = "私なら、あの星を小さな切符と呼ぶわ。"
    second = "あれから、もっと短い名前を思いついたの。"
    def decide(line, heard=()):
        snapshot = store.snapshot()
        context = build_context(snapshot, 3000., {})
        proposal = read_proposal({"note":{"text":note, "utterance":line,
                                          "links":[context.request["board"]["source"]]}},
                                 context, snapshot.notes, heard)
        assert store.commit(context.snapshot, proposal)
    decide(first)
    assert store.speech_note().utterance == first
    assert store.claim_speech(store.speech_note().id, "first")
    next_wake = store.snapshot().next_wake
    assert store.record_execution_result("first", "speak", "completed", channel="speech")
    after = store.snapshot()
    assert after.next_wake == next_wake and not after.pending_events
    decide(first, [first])
    assert store.speech_note() is None
    decide(second, [first])
    assert store.speech_note().utterance == second
    assert store.commit(store.snapshot(), ThoughtDraft())
    assert store.speech_note() is None and store.snapshot().focus is not None


def test_owned_speech_wins_over_visible_document_and_is_revocable(tmp_path):
    async def run():
        now = [3000.]
        clock = lambda: now[0]
        private = "昨日の話を静かに考え直したい。"
        spoken = "流星群のあの星、二人でどんな名前を付けたの？"
        async def model(request):
            source = next(s for s in request["sources"] if s["evidence_type"] == "user_report")
            return {"note": {"text": private, "links": [source["id"]], "utterance": spoken}}

        mind = MindRuntime(tmp_path, provider=model, clock=clock)
        await mind.start(background=False)
        bus = EventBus()
        voice = DesktopVoice(bus, None, None)
        body = DesktopAutonomy(mind.budget.path, bus, voice, mind=mind, clock=clock, dnd=AsyncMock(return_value=False))
        mind.renderer = body
        try:
            await body.start([], background=False)
            await body.control("autonomy.configure", dict(body.settings, quiet_enabled=False, daily_llm_budget=1))
            await body.control("autonomy.presence", {"busy": False, "audio_allowed": True})
            now[0] += 7
            show_document(body, clock())
            await body.observe({"type":"agent.task_completed", "payload":{"notify":True, "task_id":"test-task"}})
            await body.tick()
            assert body.intent is None and body.saying is None
            assert any(e.producer == "desktop.presence" and e.kind == "task_completed" for e in mind.store.snapshot().events)
            mind.store.append_event("desktop.dialogue", "stars", "dialogue.delivered", "星に二人で名前を付けたよ。")
            assert await mind.step()
            note = mind.store.speech_note()
            assert note.audience == "local" and note.utterance == spoken
            async def play(token, intent, *, before_playback, shared_text, **_):
                assert await before_playback() and shared_text == spoken and intent == "mind_share"
                return "completed"
            body.speech.speak = AsyncMock(side_effect=play)
            await body.tick()
            await body.saying
            assert body.speech.speak.await_count == 1 and mind.store.speech_note() is None
            assert not mind.store.recent_shared_speech()
            assert not body.store.last_spontaneous(OWNER)["text"]
            assert not await mind.step() and mind.last_outcome == "waiting"
            context = build_context(mind.store.snapshot(), clock(), {})
            assert any(s.get("spoken_to_owner") == spoken for s in context.request["sources"])
            mind.revoke_dialogue("stars")
            assert not mind.store.snapshot().notes
            assert spoken not in str(build_context(mind.store.snapshot(), clock(), {}).request)
        finally:
            await body.close()
            await mind.close()
            await voice.close()
    asyncio.run(run())


@pytest.mark.parametrize("decision", ["speak", "quiet", "withdraw", "interrupt"])
def test_transient_observation_can_end_in_speech_or_silence_without_retention(tmp_path, decision):
    async def run():
        now = [3000.]
        clock = lambda: now[0]
        spoken = "こんな日は海へ散歩に行きたいわ。"
        async def model(request):
            view = next((s for s in request["sources"] if s["id"] == "live"), None)
            if not view:  # Acknowledge onboarding before the screen is shared.
                return {"revisit_after":30}
            assert view["kind"] == "document" and view["evidence_type"] == "live_observation"
            if decision == "withdraw":
                await body.screen.stop()
            return {"note": {"text":"ふと海辺の景色を思い浮かべた。", "links":["live"],
                             "utterance": None if decision == "quiet" else spoken}}

        mind = MindRuntime(tmp_path, provider=model, clock=clock, min_interval=0)
        await mind.start(background=False)
        bus = EventBus()
        voice = DesktopVoice(bus, None, None)
        body = DesktopAutonomy(mind.budget.path, bus, voice, mind=mind, clock=clock, dnd=AsyncMock(return_value=False))
        mind.renderer = body
        try:
            await body.start([], background=False)
            await body.control("autonomy.configure", dict(body.settings, remember_screen_activity=False, quiet_enabled=False))
            await body.control("autonomy.presence", {"busy":False, "audio_allowed":True})
            assert await mind.step()
            now[0] += 31
            show_document(body, clock())
            assert await mind.step() == (decision != "withdraw")
            assert not mind.store.snapshot().notes
            assert mind.store.speech_note() is None
            if decision in {"quiet", "withdraw"}:
                assert body.intent is None and body.live_speech_observation() is None
                await body.tick()
                assert body.saying is None
            else:
                assert body.intent.live_text == spoken
                if decision == "interrupt":
                    await body.user_interaction()
                    assert body.intent is None
                else:
                    async def play(token, intent, *, before_playback, shared_text, **_):
                        assert await before_playback() and shared_text == spoken
                        return "completed"
                    body.speech.speak = AsyncMock(side_effect=play)
                    await body.tick()
                    await body.saying
                    assert not body.store.last_spontaneous(OWNER)["text"]
            assert not body.store.recent_screen_activity(OWNER)
            assert spoken not in str(body.store.snapshot())
        finally:
            await body.close()
            await mind.close()
            await voice.close()
    asyncio.run(run())
