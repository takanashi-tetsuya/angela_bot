"""Conservative active cutover. All legacy and new journals live in pytest's temporary directory."""
import asyncio
import hashlib
import sqlite3

import pytest

from services.autonomy.store import AutonomyStore
from services.mind.deliberation import quiet_mock_thought
from services.mind.runtime import MindRuntime
from services.mind.store import MindStore


OWNER = "desktop:local"


def test_active_copies_only_verified_history_without_replay_or_private_payload(tmp_path):
    clock = [100.]
    old = AutonomyStore(tmp_path / "state.sqlite", clock=lambda: clock[0])
    def finish(id_, owner=OWNER, verified=True, action="observe", status="completed"):
        assert old.start_action(owner, action, execution_id=id_, context={
            "goal": "survey", "private": "do not copy the private context",
        })
        clock[0] += 1.
        assert old.finish_action(owner, id_, status, detail="do not copy the original detail", verified=verified)
    for i in range(12):
        finish(f"opaque-{i}")
    finish("unverified", verified=False)
    finish("failed", status="failed")
    finish("other-owner", owner="other", action="stretch")
    old.log_event(OWNER, "conversation", data={"text": "do not copy the private conversation"})
    assert old.start_action(OWNER, "rest", execution_id="interrupted-before-cutover", context={"goal": "unwind"})

    async def run():
        home = tmp_path
        shadow = MindRuntime(home, mode="shadow", provider=quiet_mock_thought, clock=lambda: clock[0])
        assert await shadow.start(background=False)
        assert not any(e.producer == "legacy.autonomy" for e in shadow.store.snapshot().events)
        await shadow.close()
        active = MindRuntime(home, provider=quiet_mock_thought, clock=lambda: clock[0])
        await active.start(background=False)
        journal = active.store
        snapshot = journal.snapshot()
        history = [e for e in snapshot.events if e.producer == "legacy.autonomy"]
        actions = [e for e in history if e.kind == "history.renderer_completed"]
        assert [e.source_id for e in actions] == [
            "renderer-" + hashlib.sha256(f"opaque-{i}".encode()).hexdigest() for i in range(4, 12)]
        assert [e.at for e in actions] == list(range(105, 113))
        assert all(e.audience == "local" and e.text == "Earlier renderer-confirmed action: observe." for e in actions)
        goals = [e for e in history if e.kind == "history.intention"]
        assert len(goals) == 1 and goals[0].text.endswith("unwind.") and goals[0].at == clock[0]
        assert all("do not copy" not in e.text and "other-owner" not in e.source_id for e in snapshot.events)
        assert not snapshot.notes and journal.apply_board_effects() == 0 and journal.presentation_note() is None
        journal.revoke("legacy.autonomy", actions[0].source_id)
        await active.close()
        legacy = MindRuntime(home, mode="legacy")
        assert not await legacy.start(background=False)
        await legacy.close()
        old.finish_action(OWNER, "interrupted-before-cutover", "interrupted")
        finish("after-cutover")
        active = MindRuntime(home, provider=quiet_mock_thought, clock=lambda: clock[0])
        await active.start(background=False)
        again = [e for e in active.store.snapshot().events if e.producer == "legacy.autonomy"]
        assert {e.source_id for e in again} == {e.source_id for e in history} - {actions[0].source_id}
        await active.close()
    asyncio.run(run())


def test_missing_provenance_is_skipped_and_failure_rolls_back_marker(tmp_path):
    source = tmp_path / "state.sqlite"
    target = MindStore(tmp_path / "mind.sqlite", clock=lambda: 1000.)
    with pytest.raises(RuntimeError):
        target.import_legacy(source)
    assert target.acquire_writer()
    try:
        target.switch_mode("active")
        source.write_bytes(b"invalid sqlite fixture")
        with pytest.raises(sqlite3.DatabaseError):
            target.import_legacy(source)
        # Build an older schema lacking both provenance fields. Its free-form goal is private.
        source.unlink()
        with sqlite3.connect(source) as db:
            db.execute("CREATE TABLE state(owner TEXT,goal TEXT)")
            db.execute("INSERT INTO state VALUES(?,?)", (OWNER, "sensitive unsourced legacy goal"))
            db.execute("CREATE TABLE actions(owner TEXT, id TEXT, action TEXT, status TEXT, started REAL, ended REAL)")
            db.execute("INSERT INTO actions VALUES(?,?,?,?,?,?)", (OWNER, "no-verification", "sit", "completed", 0, 1))
        before = source.read_bytes()
        assert target.import_legacy(source) == 0 and source.read_bytes() == before
        assert not any(e.producer == "legacy.autonomy" for e in target.snapshot().events)
        with sqlite3.connect(target.path) as db:
            assert db.execute("SELECT COUNT(*) FROM imports WHERE owner=?", (OWNER,)).fetchone()[0] == 1
    finally:
        target.release_writer()


@pytest.mark.parametrize("goal,source", [("survey", "model_proposal"), ("survey", "unspecified"), ("private", "local")])
def test_model_or_unknown_goal_is_not_backfilled(tmp_path, goal, source):
    old = AutonomyStore(tmp_path / "state.sqlite")
    old.get_settings(OWNER)
    with sqlite3.connect(old.path) as db:
        db.execute("UPDATE state SET goal=?,goal_source=? WHERE owner=?", (goal, source, OWNER))
    target = MindStore(tmp_path / "mind.sqlite")
    assert target.acquire_writer()
    try:
        target.switch_mode("active")
        assert target.import_legacy(old.path) == 0
    finally:
        target.release_writer()
