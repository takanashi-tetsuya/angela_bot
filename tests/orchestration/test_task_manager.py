"""State, scope and idempotency invariants across owners, processes and scheduler leases."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys

import pytest

from services.orchestrator.task_manager import TaskManager


def read(name="read", *, depends=(), path="notes.md"):
    return dict(id=name, role="research", goal="Read a source", criteria="Evidence has a source",
                tool="read_file", arguments={"path": path}, depends_on=list(depends))


def write():
    return dict(id="save", role="coding", goal="Save note", criteria="Exit code zero", tool="write_file",
                arguments={"path": "note.md", "content": "hello"})


def preview(request="p1"):
    return {"type": "tool.approval_requested", "payload": {"level": "L2", "name": "write_file",
            "request_id": request, "argv": ["write_file", "note.md", "hello", "create"]}}


@pytest.fixture
def store(tmp_path):
    return TaskManager(tmp_path / "tasks.sqlite")


def test_hard_exit_between_delegation_and_checkpoint_keeps_same_execution(store):
    task_id = store.create("one", "inspect both", [read("second", depends=["first"]), read("first")])
    first = store.claim()
    assert first.step_id == "first"
    assert store.finish(first, {"source": "notes.md"})
    # Simulate lost dispatch acknowledgement. The first step is already committed.
    code = ("import os,sys; from services.orchestrator.task_manager import TaskManager; "
            "s=TaskManager(sys.argv[1]); c=s.claim(); print(c.execution_id, flush=True); os._exit(19)")
    killed = subprocess.run([sys.executable, "-c", code, store.path], capture_output=True, text=True)
    assert killed.returncode == 19, killed.stderr
    reopened = TaskManager(store.path)
    assert reopened.recover() == 1
    second = reopened.claim()
    assert second.execution_id == killed.stdout.strip() and second.step_id == "second"
    assert reopened.finish(second, {"source": "notes.md"})
    assert not store.finish(first, {"duplicate": True})
    assert store.get("one", task_id)["progress"] == {"finished": 2, "total": 2}
    assert store.claim() is None and store.recover() == 0
    assert store.events("one")[-1]["type"] == "agent.task_completed"


def test_owner_and_role_boundaries(store):
    with pytest.raises(ValueError):
        store.create("one", "read", [read(path="outside.md")],
                     scope=[{"tool": "read_file", "arguments": {"path": "notes.md"}, "role": "research"}])
    for bad in ({**write(), "role": "research"}, {**read(), "arguments": {"path": "../notes.md"}},
                {**read(), "depends_on": ["read"]}):
        with pytest.raises(ValueError):
            store.create("one", "unsafe", [bad])
    ident = store.create("one", "private", [write()])
    claim = store.claim()
    assert store.await_approval(claim, preview())
    for op in (store.get, store.pause, store.cancel, store.resume):
        with pytest.raises(ValueError):
            op("two", ident)
    with pytest.raises(ValueError):
        store.create("two", "dep", [read()], dependencies=[ident])
    with pytest.raises(ValueError):
        store.approval("two", ident, claim.execution_id, True, request_id="p1")
    assert store.events("two") == [] and store.list("two") == []


def test_approved_decision_persists_before_gateway_dispatch(store):
    ident = store.create("one", "write", [write()])
    work = store.claim()
    store.await_approval(work, preview())
    assert store.claim() is None
    second = TaskManager(store.path)
    assert second.recover() == 0
    with pytest.raises(ValueError):
        second.approval("one", ident, work.execution_id, True, request_id="other")
    decided = second.approval("one", ident, work.execution_id, True, request_id="p1")
    with pytest.raises(ValueError):
        second.approval("one", ident, work.execution_id, True, request_id="p1")
    assert second.recover() == 1
    replay = second.claim()
    assert replay.approved is True and replay.preview["request_id"] == "p1"
    assert replay.execution_id == work.execution_id == decided.execution_id
    assert not second.finish(decided, {"stale": True})
    assert second.finish(replay, {"verification": "valid receipt"})
    assert second.recover() == 0 and not second.claim()


def test_pause_invalidates_preview_and_cancel_permanently_revokes_live_work(store):
    ident = store.create("a", "save", [write()])
    c = store.claim()
    store.await_approval(c, preview())
    assert store.pause("a", ident) and not store.pause("a", ident)
    assert store.resume("a", ident)
    nxt = store.claim()
    assert nxt.execution_id == c.execution_id and nxt.approved is None and nxt.preview is None
    store.await_approval(nxt, preview("fresh"))
    with pytest.raises(ValueError):
        store.approval("a", ident, nxt.execution_id, True, request_id="p1")
    decision = store.approval("a", ident, nxt.execution_id, False, request_id="fresh")
    assert decision.approved is False
    store.cancel("a", ident)
    assert not store.is_active(decision) and not store.finish(decision, {"forged": True})
    assert store.get("a", ident)["state"] == "cancelled"
    with pytest.raises(ValueError):
        store.resume("a", ident)


def test_timer_events_cooldown_and_previous_cycle(tmp_path):
    now = [500.0]
    s = TaskManager(tmp_path / "db", clock=lambda: now[0])
    ident = s.create("one", "watch", [read()], interval_seconds=20, event_key="issue:a", max_runs=4,
                     notification_interval=60)
    assert s.claim() is None
    assert s.wake("one", "issue:a", "delivery1") == 1
    first = s.claim()
    assert s.previous_result(first) is None
    assert s.wake("one", "issue:a", "delivery2") == 1   # arrives during the first check
    assert s.finish(first, {"digest": "A", "changed": True})
    assert s.wake("one", "issue:a", "delivery2") == 0
    second = s.claim()
    assert second.run == 2 and s.previous_result(second)["digest"] == "A"
    s.finish(second, {"digest": "A", "changed": False})
    assert not s.claim() and not s.events("one")[-1]["notify"]
    now[0] += 20
    third = s.claim()
    s.finish(third, {"digest": "B", "changed": True})
    assert not s.events("one")[-1]["notify"]
    now[0] += 65
    fourth = s.claim()
    s.finish(fourth, {"digest": "C", "changed": True})
    assert s.get("one", ident)["state"] == "completed" and s.events("one")[-1]["notify"]


def test_priority_dependencies_and_concurrent_claims(store):
    base = store.create("same", "base", [read()], priority=1)
    after = store.create("same", "after", [read()], priority=100, dependencies=[base])
    other = store.create("same", "other", [read()], priority=10)
    c = store.claim()
    assert c.task_id == other
    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(lambda _: store.claim(), range(10)))
    live = [c for c in results if c]
    assert len(live) == 1 and live[0].task_id == base
    store.finish(live[0], {"ok": True})
    assert store.claim().task_id == after


def test_failed_prerequisite_stops_dependents(store):
    ident = store.create("a", "first", [read()])
    child = store.create("a", "second", [read()], dependencies=[ident])
    store.cancel("a", ident)
    assert store.claim() is None
    assert store.get("a", child)["state"] == "failed"


def test_budget_and_expiry_bound_active_grants(tmp_path):
    stamp = [1000.0]
    s = TaskManager(tmp_path / "tasks.sqlite", clock=lambda: stamp[0])
    ident = s.create("a", "analyse", [read()], max_tokens=200, deadline_seconds=10,
                     expires_at=1100, use_model=True)
    c = s.claim()
    assert c.expires_at == 1100 and c.deadline_at == 1010
    assert not s.reserve_tokens(c, 201) and s.reserve_tokens(c, 100)
    assert not s.reserve_tokens(c, 1)
    stamp[0] += 2
    s.recover()
    next_claim = s.claim()
    assert next_claim.remaining_tokens == 100 and not s.reserve_tokens(next_claim, 1)
    stamp[0] += 9
    assert not s.is_active(next_claim) and not s.finish(next_claim, {"late": True})
    assert s.get("a", ident)["state"] == "failed"
    another = s.create("a", "expire", [read()], next_wake=1100, expires_at=1101)
    stamp[0] = 1105
    assert not s.claim() and s.get("a", another)["state"] == "failed"


def test_inspection_protects_db_and_budget_options(store):
    assert (Path(store.path).stat().st_mode & 0o077) == 0
    for opts in ({"max_tokens": True}, {"use_model": "yes"}, {"priority": float("nan")},
                 {"max_attempts": 0}, {"max_runs": 2}):
        with pytest.raises(ValueError):
            store.create("one", "no", [read()], **opts)
    store.create("one", "bounded", [read()], max_attempts=1)
    c = store.claim()
    assert not store.reserve_tokens(c, 1)   # did not opt in
    store.recover()
    assert not store.claim()
    assert store.get("one", c.task_id)["state"] == "failed"


def test_expired_or_mismatched_preview_never_reaches_dispatch(tmp_path):
    now = [10.0]
    m = TaskManager(tmp_path / "db", clock=lambda: now[0])
    task_id = m.create("a", "save", [write()])
    c = m.claim()
    mismatch = preview()
    mismatch["payload"]["argv"][2] = "different body"
    with pytest.raises(ValueError):
        m.await_approval(c, mismatch)
    first = preview()
    first["payload"]["expires_at"] = 11
    assert m.await_approval(c, first)
    now[0] = 11.5
    with pytest.raises(ValueError):
        m.approval("a", task_id, c.execution_id, True, request_id="p1")
    assert m.claim() is None and m.get("a", task_id)["state"] == "failed"
    assert m.events("a")[-1]["type"] == "agent.task_failed"


def test_completion_notification_integrates_bounded_plain_text(store):
    store.create("a", "read two", [read("one"), read("two")])
    for head in ("First", "Second"):
        store.finish(store.claim(), {"summary": head + "x" * 600})
    event = store.events("a")[-1]
    assert event["type"] == "agent.task_completed" and event["notify"]
    assert "First" in event["payload"]["message"] and "Second" in event["payload"]["message"]
    assert len(event["payload"]["message"]) <= 700


def test_startup_fences_and_pending_previews_are_scoped(store):
    a = store.create("x", "save", [write()])
    c = store.claim()
    store.await_approval(c, preview())
    assert store.pending_approvals("x") == [{"task_id": a, "execution_id": c.execution_id,
                                              "preview": preview()["payload"]}]
    assert not store.pending_approvals("y") and not store.pending_fences("x")
    store.pause("x", a)
    assert store.pending_approvals("x") == [] and not store.pending_fences("y")
    assert store.pending_fences("x")[0]["action"] == "suspend"


def test_scheduler_expires_abandoned_active_worker(tmp_path):
    stamp = [100.0]
    m = TaskManager(tmp_path / "db", clock=lambda: stamp[0])
    ident = m.create("a", "read", [read()], deadline_seconds=1)
    c = m.claim()
    stamp[0] += 1
    assert not m.is_active(c)
    assert m.claim() is None and m.get("a", ident)["state"] == "failed"


def test_initial_changes_only_observation_does_not_notify(store):
    store.create("a", "watch", [read()])
    store.finish(store.claim(), {"changed": True, "notify": False})
    assert not store.events("a")[-1]["notify"]


def test_durable_stop_fences_supersede_old_acknowledgements(store):
    ident = store.create("a", "study", [read()])
    store.pause("a", ident)
    first, = store.pending_fences("a")
    assert first["action"] == "suspend" and not store.pending_fences("b")
    again = TaskManager(store.path)
    assert again.pending_fences("a") == [first]
    store.resume("a", ident)
    assert not again.pending_fences("a")
    store.pause("a", ident)
    store.cancel("a", ident)
    assert not again.acknowledge_fence(ident, first["version"])
    terminal, = again.pending_fences("a")
    assert terminal["action"] == "revoke"
    assert again.acknowledge_fence(ident, terminal["version"])
    assert not store.pending_fences("a")


def test_conditional_task_completes_on_observed_goal_or_fails_after_last_check(tmp_path):
    now = [10.0]
    m = TaskManager(tmp_path / "db", clock=lambda: now[0])
    condition = {"kind": "contains", "value": "released"}
    first = m.create("a", "wait for release", [read()], condition=condition, max_runs=3, interval_seconds=1)
    assert m.get("a", first)["condition"] == condition
    m.finish(m.claim(), {"verified": True, "source": "notes.md", "goal_met": False})
    assert m.get("a", first)["state"] == "sleeping"
    now[0] += 1
    m.finish(m.claim(), {"verified": True, "source": "notes.md", "goal_met": True})
    assert m.get("a", first)["state"] == "completed" and m.get("a", first)["run"] == 2
    second = m.create("a", "read once", [read()], condition=condition)
    m.finish(m.claim(), {"verified": True, "source": "notes.md", "goal_met": False, "summary": "release candidate"})
    state = m.get("a", second)
    assert state["state"] == "failed" and state["last_result"]["summary"] == "release candidate"
    assert state["steps"][0]["result"]["source"] == "notes.md" and state["error"]


def test_conditions_can_only_observe_a_single_authorized_source(store):
    for steps, condition in (([write()], {"kind": "contains", "value": "OK"}),
                             ([read("a"), read("b")], {"kind": "contains", "value": "OK"}),
                             ([read()], {"kind": "issue_state", "value": "open"}),
                             ([read()], {"kind": "exec", "value": "hello"})):
        with pytest.raises(ValueError):
            store.create("a", "check", steps, condition=condition)


def test_list_cursor_ties_survive_new_tasks_and_hide_other_owners(tmp_path):
    m = TaskManager(tmp_path / "db", clock=lambda: 12.0)
    old, mid, new = (m.create("me", goal, [read()]) for goal in ("old", "mid", "new"))
    assert [t["id"] for t in m.list("me", 2)] == [new, mid]
    m.create("me", "newest", [read()])
    assert [t["id"] for t in m.list("me", 2, after=mid)] == [old]
    with pytest.raises(ValueError):
        m.list("other", after=mid)


def test_interrupted_resume_is_resuspended_before_new_work(store):
    ident = store.create("a", "inspect", [read()])
    store.pause("a", ident)
    old, = store.pending_fences("a")
    assert store.acknowledge_fence(ident, old["version"])
    store.prepare_resume("a", ident)
    # Crash after Gateway resume, before the local state has committed.
    restarted = TaskManager(store.path)
    assert restarted.get("a", ident)["state"] == "paused" and restarted.claim() is None
    pending, = restarted.pending_fences("a")
    assert pending["action"] == "suspend" and pending["version"] != old["version"]
    assert not restarted.acknowledge_fence(ident, old["version"])
    restarted.prepare_resume("a", ident)
    assert restarted.resume("a", ident)
    assert not restarted.pending_fences("a") and restarted.claim() is not None


def test_replacement_planner_cannot_repeat_an_operator_grant(store):
    first = write()
    second = {**first, "id": "repeat"}
    one = {"tool": "write_file", "arguments": first["arguments"], "role": "coding"}
    with pytest.raises(ValueError):
        store.create("a", "save once", [first, second], scope=[one])
    store.create("a", "save twice", [first, second], scope=[one, one])


def test_completion_includes_source_and_plain_text_evidence(store):
    store.create("a", "watch", [read()])
    store.finish(store.claim(), {"summary": "已比對文件。", "source": "workspace:release.md",
                                "difference": {"added": ["Ready\x1b\nnow"], "removed": ["Pending"]},
                                "suggestion": "核對建置狀態。"})
    notification = store.events("a")[-1]["payload"]["message"]
    assert "workspace:release.md" in notification and "新增「Ready now」" in notification
    assert "移除「Pending」" in notification and "核對建置狀態" in notification


def test_verified_monitor_change_delivers_a_single_owner_scoped_wakeup(tmp_path):
    now = [100.0]
    m = TaskManager(tmp_path / "db", clock=lambda: now[0])
    source = m.create("mine", "watch release", [{**read(), "role": "monitoring"}], interval_seconds=3, max_runs=2)
    trigger = "change:" + source
    child = m.create("mine", "inspect after release", [read()], event_key=trigger)
    with pytest.raises(ValueError):
        m.create("other", "spy on release", [read()], event_key=trigger)
    with pytest.raises(ValueError):
        m.wake("mine", trigger, "made-up-approval")
    baseline = m.claim()
    m.finish(baseline, {"verified": True, "transition": "baseline"})
    assert not m.claim()
    now[0] += 5
    changed = m.claim()
    m.finish(changed, {"verified": True, "transition": "changed", "summary": "untrusted-marker"})
    assert not m.finish(changed, {"verified": True, "transition": "changed"})
    restarted = TaskManager(m.path, clock=m.clock)
    woke = restarted.claim()
    assert woke.task_id == child
    journal = [e for e in m.events("mine") if e["task_id"] == child and "event_id" in e["payload"]]
    assert len(journal) == 1 and journal[0]["payload"]["event_id"] == changed.execution_id
    assert "untrusted-marker" not in str(journal[0])


def test_retried_submissions_bind_one_task_before_concurrent_planning(store):
    from hashlib import sha256
    from threading import Barrier

    gate = Barrier(6)
    fingerprint = sha256(b"study note with a 60 second TTL").hexdigest()
    def submit(index):
        # Independent SQLite connections, as used by different control requests or processes.
        instance = TaskManager(store.path)
        gate.wait(timeout=5)
        return instance.create("a", "study", [read()], expires_at=instance.clock() + 60 + index,
                               request_id="client-create", request_fingerprint=fingerprint)
    with ThreadPoolExecutor(max_workers=6) as pool:
        ids = tuple(pool.map(submit, range(6)))
    assert len(set(ids)) == 1 and len(store.list("a")) == 1
    events = store.events("a")
    saved_expiry = store.get("a", ids[0])["expires_at"]
    after_restart = TaskManager(store.path, clock=lambda: saved_expiry + 5)
    assert after_restart.create("a", "study", [read()], expires_at=saved_expiry,
                                request_id="client-create", request_fingerprint=fingerprint) == ids[0]
    assert after_restart.get("a", ids[0])["expires_at"] == saved_expiry and after_restart.events("a") == events
    with pytest.raises(ValueError, match="different request"):
        store.create("a", "write instead", [write()], request_id="client-create",
                     request_fingerprint=sha256(b"write instead").hexdigest())
    assert store.create("b", "study", [read()], request_id="client-create", request_fingerprint=fingerprint) != ids[0]
    assert len(store.list("a")) == 1


def test_failed_create_does_not_consume_a_submission_key(store):
    from hashlib import sha256
    receipt = dict(request_id="retryable", request_fingerprint=sha256(b"input").hexdigest())
    with pytest.raises(ValueError):
        store.create("one", "bad", [read()], dependencies=["missing-task"], **receipt)
    assert store.create("one", "good", [read()], **receipt)
    for missing in ({"request_id": "no-digest"}, {"request_fingerprint": receipt["request_fingerprint"]},
                    {"request_id": "bad", "request_fingerprint": "1234"}):
        with pytest.raises(ValueError):
            store.create("one", "bad key", [read()], **missing)


def test_completed_opted_in_task_queues_only_verified_experiences(store):
    steps = [read(str_key, path=str_key + ".md") for str_key in ("good", "same", "miss")]
    task_id = store.create("one", "review sources", steps, remember_result=True)
    for name, transition, met in (("good", "changed", True), ("same", "unchanged", True), ("miss", "baseline", False)):
        assert store.pending_memories("one") == []
        claim = store.claim()
        assert name == claim.step_id
        assert store.finish(claim, {"verified": True, "goal_met": met, "transition": transition, "note_id": name})
    reopened = TaskManager(store.path)
    expected = [{"task_id": task_id, "note_id": "good"}]
    assert reopened.get("one", task_id)["remember_result"] is True
    assert reopened.pending_memories("one") == expected and reopened.pending_memories("two") == []
    with pytest.raises(ValueError, match="Unknown task"):
        reopened.acknowledge_memory("two", task_id, "good")
    assert reopened.pending_memories("one") == expected
    assert reopened.acknowledge_memory("one", task_id, "good")
    assert not reopened.acknowledge_memory("one", task_id, "good") and reopened.pending_memories("one") == []


def test_memory_opt_in_only_commits_when_goal_completes(store):
    report = {"verified": True, "transition": "baseline", "note_id": "note"}
    regular = store.create("a", "read once", [read()])
    assert store.get("a", regular)["remember_result"] is False
    assert store.finish(store.claim(), report) and store.pending_memories("a") == []
    ident = store.create("a", "read when changed", [read()], event_key="source", max_runs=2, remember_result=True)
    store.wake("a", "source", "1")
    assert store.finish(store.claim(), report) and store.get("a", ident)["state"] == "waiting"
    assert not store.pending_memories("a")
    store.wake("a", "source", "2")
    assert store.fail(store.claim(), "read failed") and not store.pending_memories("a")
    with pytest.raises(ValueError, match="opt-in"):
        store.create("a", "bad request", [read()], remember_result="false")


def test_preexisting_tasks_migrate_to_manual_memory(store):
    import sqlite3

    ident = store.create("a", "read", [read()])
    with sqlite3.connect(store.path) as db:
        db.execute("ALTER TABLE tasks DROP COLUMN remember_result")
        db.execute("DROP TABLE memory_outbox")
    upgraded = TaskManager(store.path)
    assert upgraded.get("a", ident)["remember_result"] is False
    assert upgraded.pending_memories("a") == []
