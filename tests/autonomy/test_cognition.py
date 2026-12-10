import asyncio
import json

import pytest

from services.autonomy.cognition import Cognition
from services.autonomy.store import AutonomyStore
from services.proactive.research_notes import ResearchNotes


OWNER = "desktop:local"
CHOICE = {"action":"observe", "goal":"survey", "attention":"room", "reason":"静かに周囲を見る",
          "priority":12, "duration":10.0, "next_evaluation":60.0, "speak":False, "interruptible":True}


def test_state_restart_action_receipts_and_real_episodic_memory(tmp_path):
    from services.core.plugin_manager import task_experience

    path = tmp_path / "autonomy" / "state.sqlite"
    store = AutonomyStore(path)
    store.set_settings(OWNER, busy=True, daily_llm_budget=2)
    store.update(OWNER, goal="survey", attention="room")
    interrupted = store.start_action(OWNER, "walk", execution_id="a")
    assert interrupted and not store.start_action(OWNER, "rest", execution_id="b")
    store = AutonomyStore(path)
    assert store.get_settings(OWNER)["busy"]
    assert store.recover(OWNER) == 1
    state = store.snapshot(OWNER)
    assert state["current_goal"] == "survey" and state["current_activity"] == "idle"
    assert state["action_history"][0]["status"] == "interrupted"
    assert not store.finish_action(OWNER, "a", "completed", verified=True)

    for ident in ("b","c"):
        assert store.start_action(OWNER, "observe", execution_id=ident, context={"attention":"room"})
        assert store.finish_action(OWNER, ident, "completed", verified=True)
    assert store.start_action(OWNER, "rest", execution_id="d")
    assert store.finish_action(OWNER, "d", "unavailable")
    reflection = store.snapshot(OWNER)["last_reflection"]
    assert reflection["action"] == "observe" and reflection["verified"] and reflection["execution_id"] == "c"
    assert store.snapshot("another")["last_reflection"] is None
    assert store.flush_experiences("another") == 0
    assert AutonomyStore(path).flush_experiences(OWNER) == 1
    assert AutonomyStore(path).flush_experiences(OWNER) == 0
    import hashlib
    note = hashlib.sha256(b'["desktop:local","b"]').hexdigest()
    receipt = task_experience(path.parent / "experience", OWNER).recall("desktop-motion", note)["receipt"]
    assert receipt["tool"] == "renderer.observe" and receipt["trust"] == "renderer_receipt"
    assert not {"goal", "reason", "detail"}.intersection(receipt)


def test_bad_motion_or_settings_cannot_replace_valid_configuration(tmp_path):
    store = AutonomyStore(tmp_path / "db")
    for invalid in ({"daily_llm_budget":241}, {"enabled":"false"}, {"unrelated":True}):
        with pytest.raises(ValueError):
            store.set_settings(OWNER, **invalid)
    assert store.get_settings(OWNER)["enabled"]
    with pytest.raises(ValueError):
        store.start_action(OWNER, "exec")
    assert not store.snapshot(OWNER)["action_history"]


def test_secure_task_projection_replays_real_notes_once(tmp_path):
    store = AutonomyStore(tmp_path / "state.sqlite")
    notes = ResearchNotes(tmp_path / "notes.sqlite")
    owner, task_id = OWNER, "task-id"
    for execution, verified in (("good", True), ("bad", False)):
        notes.record(owner, task_id, execution, {"verified":verified, "digest":execution * 12, "source":"private/path",
                     "tool":"read_file", "summary":"private contents", "finding":"updated", "observed_at":"2026-11-23T12:00:00Z"})
    assert not store.record_task_outcome(owner, task_id, "good", {"digest":"forged"}, notes)
    assert store.sync_tasks(owner,notes) == 2 and store.sync_tasks(owner,notes) == 0
    assert not store.sync_tasks("another",notes)
    state = store.snapshot(owner)
    assert state["last_reflection"]["task_id"] == task_id
    assert "private" not in json.dumps(state)
    assert [e["kind"] for e in state["recent_observations"]] == ["task.step_verified"]


def test_event_coalescing_privacy_and_new_event_during_model_call(tmp_path):
    async def check():
        now, entered, release = [1000.], asyncio.Event(), asyncio.Event()
        path = tmp_path / "autonomy.sqlite"
        store = AutonomyStore(path, clock=lambda:now[0])
        requests = []
        async def provider(req):
            requests.append(req)
            entered.set()
            await release.wait()
            return CHOICE
        cog = Cognition(store, OWNER, provider, clock=lambda:now[0], min_interval=0)
        assert await cog.decide(["observe"]) is None
        cog.offer("psychology_changed", {"emotion":"happy", "text":"secret1"})
        cog.offer("psychology_changed", {"emotion":"curious", "title":"secret2", "revision":3})
        first = asyncio.create_task(cog.decide(["observe"], context={"chat":"secret3", "llm_budget":2}))
        await asyncio.wait_for(entered.wait(), 1)
        cog.offer("psychology_changed", {"revision":4})
        assert await cog.decide(["observe"]) is None
        release.set()
        assert (await first).action == "observe"
        assert "secret" not in json.dumps(requests)
        assert requests[0]["signals"] == [{"event":"psychology_changed", "count":2,
                                          "measurements":{"emotion":"curious","revision":3}, "age_seconds":0}]
        assert store.snapshot(OWNER)["pending_intentions"] == [CHOICE]
        second = await cog.decide(["observe"], context={"llm_budget":2})
        assert second and requests[-1]["signals"][0]["measurements"] == {"revision":4}
        assert store.start_action(OWNER,"observe",execution_id="abc")
        assert not store.snapshot(OWNER)["pending_intentions"]
        cog.offer("welcome_back")
        cog = Cognition(AutonomyStore(path,clock=lambda:now[0]),OWNER,provider,min_interval=0)
        assert await cog.decide(["observe"],context={"llm_budget":2}) is None
        now[0] += 86400
        assert await cog.decide(["observe"],context={"llm_budget":2}) is None  # expired social cue
        cog.offer("task_completed")
        assert await cog.decide(["observe"],context={"llm_budget":2})
        await cog.close()
    asyncio.run(check())


def test_rejected_decisions_timeout_and_backoff_after_restart(tmp_path):
    async def check():
        t, attempts = [300.], []
        db = tmp_path / "policy.sqlite"
        store = AutonomyStore(db,clock=lambda:t[0])
        async def invalid(req):
            attempts.append(req)
            return {**CHOICE, "action":"shell", "settings":{"enabled":True}}
        cog = Cognition(store, OWNER, invalid, min_interval=0, retry_delay=10)
        cog.offer("agent.task_completed")
        assert await cog.decide(["observe"]) is None
        assert not store.snapshot(OWNER)["pending_intentions"]
        async def slow(req):
            attempts.append(req)
            await asyncio.Future()
        cog = Cognition(AutonomyStore(db,clock=lambda:t[0]), OWNER, slow, timeout=0.01, min_interval=0,retry_delay=10)
        assert await cog.decide(["observe"]) is None and len(attempts) == 1
        t[0] += 10
        assert await cog.decide(["observe"]) is None and len(attempts) == 2
        t[0] += 19
        assert await cog.decide(["observe"]) is None and len(attempts) == 2
        assert [r["kind"] for r in store.snapshot(OWNER)["recent_observations"]].count("cognition.unavailable") == 2
        await cog.close()
    asyncio.run(check())


def test_cancellation_propagates_and_zero_budget_never_calls_provider(tmp_path):
    async def check():
        store = AutonomyStore(tmp_path / "db")
        begun, ended = asyncio.Event(), asyncio.Event()
        async def slow(req):
            begun.set()
            try:
                await asyncio.Future()
            finally:
                ended.set()
        cog = Cognition(store, OWNER, slow)
        cog.offer("welcome_back")
        assert await cog.decide(["observe"],context={"llm_budget":0}) is None
        assert not begun.is_set()
        task = asyncio.create_task(cog.decide(["observe"]))
        await asyncio.wait_for(begun.wait(),1)
        await cog.close()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert ended.is_set() and not store.snapshot(OWNER)["pending_intentions"]
        assert store.snapshot(OWNER)["recent_observations"][0]["kind"] == "cognition.cancelled"
    asyncio.run(check())


def test_goal_continuity_without_turning_proposals_into_facts(tmp_path):
    from services.autonomy.model import Decision

    store = AutonomyStore(tmp_path / "db")
    store.update(OWNER, goal="private input from another workflow")
    ctx = store.model_context(OWNER)
    assert not ctx["current_goal"] and "private" not in json.dumps(ctx)
    draft = Decision(**{**CHOICE, "goal":"Look around"})
    store.intend(OWNER, draft)
    assert store.model_context(OWNER)["prior_intentions"][0]["goal"] == "Look around"
    action = store.start_action(OWNER, "observe", context={"attention":"room","goal":"Look around"})
    ctx = store.model_context(OWNER)
    assert ctx["current_goal"] == {"intention":"Look around","source":"model_proposal"}
    assert not ctx["last_reflection"] and not ctx["confirmed_experience"]
    store.finish_action(OWNER, action, "completed", verified=True)
    assert store.flush_experiences(OWNER) == 1
    ctx = AutonomyStore(store.path).model_context(OWNER)
    assert ctx["last_reflection"] == {"source":"desktop.renderer","action":"observe","attention":"room","status":"completed"}
    assert ctx["confirmed_experience"] == [{"action":"observe","attention":"room","source":"renderer_receipt"}]


def test_daily_plan_checkpoints_are_ordered_persistent_and_renderer_verified(tmp_path):
    now = [1700000000.]
    path = tmp_path / "state.sqlite"
    store = AutonomyStore(path, clock=lambda:now[0])
    caps = ["observe","walk","stretch","rest","idle"]
    plan = store.plan(OWNER,caps)
    assert [s["action"] for s in plan["milestones"]] == ["observe","walk","rest"]
    assert plan["next_action"] == "observe"

    def perform(action, status="completed", verified=True):
        ident = store.start_action(OWNER,action,context={"plan_id":"forged","plan_phase":"forged"})
        assert store.finish_action(OWNER,ident,status,verified=verified)
        return ident

    perform("walk")
    perform("observe","interrupted")
    perform("observe",verified=False)
    assert store.snapshot(OWNER)["plan"] == plan
    observation = perform("observe")
    assert store.plan(OWNER,["rest","observe"])["status"] == "waiting_for_capability"
    store = AutonomyStore(path,clock=lambda:now[0])
    after = store.plan(OWNER,["stretch","rest"])
    assert after["id"] == plan["id"] and after["next_action"] == "stretch"
    assert after["milestones"][0]["execution_id"] == observation
    movement = perform("stretch")
    rest = perform("rest")
    done = store.snapshot(OWNER)["plan"]
    assert done["next_action"] is None and done["status"] == "completed"
    assert [step["execution_id"] for step in done["milestones"]] == [observation,movement,rest]
    assert store.plan(OWNER,caps) == done
    now[0] += 86400
    tomorrow = store.plan(OWNER,caps)
    assert tomorrow["id"] != done["id"] and tomorrow["next_action"] == "observe"


def test_concurrent_reservation_and_recovery_preserve_budget(tmp_path):
    now = [1000.0]
    path = tmp_path / "shared.sqlite"
    left, right = (AutonomyStore(path,clock=lambda:now[0]) for _ in range(2))
    left.offer(OWNER, "task_completed", {})
    old = left.reserve(OWNER, 2, 0, lease_seconds=10)
    assert old and right.reserve(OWNER,2,0) is None
    now[0] += 11
    recovered = right.reserve(OWNER,2,0)
    assert recovered
    left.settle(OWNER, old, success=True, retry_delay=1)
    right.settle(OWNER, recovered, success=False, retry_delay=1)
    now[0] += 5
    assert left.reserve(OWNER,2,0) is None


def test_presentation_survives_event_rotation_and_migrates_an_older_store(tmp_path):
    import sqlite3

    path = tmp_path / "state.sqlite"
    store = AutonomyStore(path, clock=lambda:1234.5)
    owner = OWNER
    assert store.presentation_context(owner) == {"interaction_at":0.0,"emotion":"neutral","intensity":0.3,"revision":0}
    store.log_event(owner, "user.interaction")
    store.log_event(owner, "psychology.emotion",data={"emotion":"curious","intensity":0.8})
    store.log_event(owner, "psychology.revision",data={"revision":11})
    expected = {"interaction_at":1234.5,"emotion":"curious","intensity":0.8,"revision":11}
    assert store.presentation_context(owner) == expected
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE presentation")  # Data created before the durable projection existed.
    store = AutonomyStore(path)
    assert store.presentation_context(owner) == expected
    for _ in range(260):
        store.log_event(owner, "other.observation")
    assert {e["kind"] for e in store.snapshot(owner)["recent_observations"]} == {"other.observation"}
    assert AutonomyStore(path).presentation_context(owner) == expected
    with pytest.raises(ValueError):
        store.log_event(owner, "psychology.emotion", data={"emotion":"curious","intensity":1.5})
    with pytest.raises(ValueError):
        store.log_event(owner, "psychology.revision", data={"revision":-1})
    assert store.presentation_context(owner) == expected
    assert store.presentation_context("another")["revision"] == 0
