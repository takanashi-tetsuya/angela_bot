import json
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest
from pydantic import ValidationError

from services.mind.model import ActionIntent, NoteDraft, ThoughtDraft
from services.mind.store import MindStore


@pytest.fixture
def life(tmp_path):
    now = [5000.]
    return MindStore(tmp_path / "mind.sqlite", clock=lambda: now[0]), now


def thought(text, *links, activity=None, sort=None, version=1):
    intent = ActionIntent(version=version, order=sort) if sort else None
    return ThoughtDraft(note=NoteDraft(text=text, links=list(links), activity=activity, audience="shareable"),
                        intent=intent, revisit_after=90.)


def test_upgrading_existing_private_notes_does_not_volunteer_their_text(life):
    store, now = life
    snapshot = store.snapshot()
    draft = ThoughtDraft(note=NoteDraft(text="自分の手帳にだけ書いた言葉。", links=[snapshot.board.event_id]))
    assert store.commit(snapshot, draft)
    with sqlite3.connect(store.path) as db:
        db.execute("ALTER TABLE notes DROP COLUMN utterance")
        db.execute("PRAGMA user_version=5")
    upgraded = MindStore(store.path, clock=lambda: now[0])
    assert upgraded.snapshot().notes[0].text == draft.note.text
    assert upgraded.snapshot().notes[0].utterance is None and upgraded.speech_note() is None


def test_idempotent_owner_scoped_events_notes_restart_and_lock(life):
    store, _ = life
    assert store.acquire_writer()
    try:
        other = MindStore(store.path)
        assert not other.acquire_writer()
        command = ("import sys; from services.mind.store import MindStore; "
                   "print(MindStore(sys.argv[1]).acquire_writer())")
        assert subprocess.check_output([sys.executable, "-c", command, str(store.path)], text=True).strip() == "False"
        ref = store.append_event("desktop", "r1", "heard", "一次")
        assert ref == other.append_event("desktop", "r1", "heard", "一次")
        seen = other.snapshot()
        assert [e.text for e in seen.events if e.id == ref] == ["一次"]
        assert store.commit(seen, thought("気になる。", ref))
        assert not store.commit(seen, thought("duplicate", ref))
        separate = MindStore(store.path, owner="different")
        assert ref != separate.append_event("desktop", "r1", "heard", "other")
        assert separate.snapshot().notes == []
        assert other.snapshot().notes[0].links == [ref]
        assert other.snapshot().next_wake == 5090
    finally:
        store.release_writer()
    assert other.acquire_writer()
    other.release_writer()


def test_user_interrupts_but_unrelated_events_wait_their_turn(life):
    store, now = life
    first = store.snapshot()
    store.append_event("body", "a", "completed", "a")
    assert store.commit(first, thought("board", first.board.event_id))
    assert store.snapshot().next_wake == now[0]
    stale = store.snapshot()
    store.append_event("user", "m", "interruption", foreground=True)
    assert not store.commit(stale, thought("stale", stale.board.event_id))
    assert [n.text for n in store.snapshot().notes] == ["board"]


def test_only_supplied_evidence_allowed_and_private_context_taints(life):
    store, _ = life
    private = store.append_event("desktop", "r1", "heard", "秘密")
    seen = store.snapshot()
    with pytest.raises(ValueError):
        store.commit(seen, thought("不能引用", "not-in-the-snapshot"))
    filtered = seen.model_copy(update={"events": [e for e in seen.events if e.id != private]})
    with pytest.raises(ValueError):
        store.commit(filtered, thought("不能引用", private))
    assert store.commit(seen, thought("derived", seen.board.event_id))
    note = store.snapshot().notes[0]
    assert note.audience == "local" and note.links == [seen.board.event_id]
    assert store.commit(store.snapshot(), thought("second generation", note.id, activity="walk",
                                                 sort=["sea", "moon", "forest"]))
    in_flight = store.snapshot()
    store.revoke("desktop", "r1")
    assert not store.commit(in_flight, thought("late", note.id))
    assert store.apply_board_effects() == 0
    assert store.snapshot().notes == []
    assert store.presentation_note() is None
    assert store.board().version == 1
    store.append_event("desktop", "r1", "heard", "秘密")
    assert all(e.id != private for e in store.snapshot().events)
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT COUNT(*) FROM notes WHERE text!=''").fetchone()[0] == 0
        assert db.execute("SELECT status,parameters FROM effects").fetchone() == ("revoked", "{}")
    version = store.snapshot().version
    store.revoke("desktop", "r1")
    assert store.snapshot().version == version


def test_revoke_before_delivery_and_racing_commits(life):
    store, _ = life
    store.revoke("chat", "gone")
    store.append_event("chat", "gone", "heard", "already forgotten")
    start = store.snapshot()
    assert all(e.producer != "chat" for e in start.events)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: store.commit(start, thought("one", start.board.event_id)), range(4)))
    assert results.count(True) == 1
    assert len(store.snapshot().notes) == 1


def test_board_commit_apply_recovery_conflicts_receipts(life):
    store, _ = life
    first = store.snapshot()
    assert store.commit(first, thought("try a different order", first.board.event_id, sort=["sea", "forest", "moon"]))
    # Restart between note commit and board commit.
    other = MindStore(store.path)
    assert other.apply_board_effects() == 1
    assert store.apply_board_effects() == 0
    second = store.snapshot()
    assert second.board.last_editor == "angela"
    first_change = store.board_history()[0]
    assert second.board.version == 2 and first_change.links == [second.notes[0].id]
    assert json.loads(first_change.text)["order"] == ["sea", "forest", "moon"]
    next_order = ["moon", "forest", "sea"]
    assert store.commit(second, thought("try again", second.board.event_id, sort=next_order, version=2))
    user_order = ["forest", "moon", "sea"]
    third = store.edit_board(2, user_order, "human-1")
    assert store.edit_board(2, user_order, "human-1") == third
    with pytest.raises(ValueError):
        store.edit_board(2, next_order, "human-1")
    assert store.apply_board_effects() == 1
    assert store.apply_board_effects() == 0
    assert store.board() == third
    assert [e.kind for e in store.snapshot().events].count("board.conflict") == 1
    before_edit = store.snapshot()
    store.edit_board(3, next_order, "human-2")
    assert not store.commit(before_edit, thought("prior board", before_edit.board.event_id))
    with pytest.raises(ValueError):
        store.edit_board(3, ["moon"] * 3, "bad")


def test_mode_rollback_discards_unsent_work_and_limits_to_fresh_focus(life):
    store, now = life
    store.switch_mode("active")
    snapshot = store.snapshot()
    assert store.commit(snapshot, thought("I want to try it", snapshot.board.event_id, activity="walk",
                                         sort=["sea", "forest", "moon"]))
    assert store.presentation_note().activity == "walk"
    store.switch_mode("legacy")
    assert store.presentation_note() is None
    store.switch_mode("active")
    assert store.apply_board_effects() == 0
    assert store.presentation_note() is None
    seen = store.snapshot()
    assert store.commit(seen, thought("look closely", seen.board.event_id, activity="observe"))
    note = store.presentation_note()
    assert store.claim_activity(note.id, "renderer:one")
    assert store.presentation_note() is None
    assert not MindStore(store.path, clock=store.clock).claim_activity(note.id, "renderer:two")
    seen = store.snapshot()
    assert store.commit(seen, thought("a little walk", seen.board.event_id, activity="walk"))
    now[0] += 601
    assert store.presentation_note() is None


def test_hypothetical_effects_do_not_edit_shared_work(life):
    store, _ = life
    store.switch_mode("shadow")
    s = store.snapshot()
    assert store.commit(s, thought("imagine", s.board.event_id, sort=["sea", "forest", "moon"], activity="sit"))
    assert store.apply_board_effects() == 0
    assert store.presentation_note() is None


def test_schema_denies_unknown_capabilities_unbounded_or_evidence_free_effect(life):
    with pytest.raises(ValidationError):
        ActionIntent(capability="run.command", version=1, order=["a", "b"])
    with pytest.raises(ValidationError):
        ThoughtDraft(intent=ActionIntent(version=1, order=["a", "b"]))
    with pytest.raises(ValidationError):
        ThoughtDraft(revisit_after=float("inf"))
    with pytest.raises(ValidationError):
        NoteDraft(text=" ", links=[])


def test_explicit_share_intent_requires_public_context_and_is_rechecked_before_audio(life):
    store, _ = life
    snapshot = store.snapshot()
    assert store.commit(snapshot, thought("I might share this later.", snapshot.board.event_id))
    assert store.speech_note() is None
    note = NoteDraft(text="話してもいい？", kind="question", links=[snapshot.board.event_id], audience="shareable",
                     activity="sit", speak=True, emotion="curious")
    assert store.commit(store.snapshot(), ThoughtDraft(note=note))
    eligible = store.speech_note()
    assert MindStore(store.path, clock=store.clock).speech_note().emotion == "curious"
    assert store.claim_speech(eligible.id, "utterance")
    assert store.speech_note() is None and store.speech_current(eligible.id)
    assert store.claim_activity(eligible.id, "body")
    assert store.execution_status("utterance") == "unknown"
    assert not store.record_execution_result("utterance", "sit", "completed")
    assert store.record_execution_result("utterance", "speak", "completed", channel="speech")
    assert not store.speech_current(eligible.id)
    assert not store.record_execution_result("utterance", "speak", "failed", channel="speech")
    assert store.execution_status("utterance") == "completed"
    assert store.record_execution_result("body", "sit", "interrupted")
    assert [e.links for e in store.snapshot().events if e.kind == "speech.result"] == [[eligible.id]]
    store.append_event("desktop.activity", "date:editor", "changed", "editor changed")
    assert store.commit(store.snapshot(), ThoughtDraft(note=note))
    latest = store.snapshot().notes
    assert len(latest) == 3 and store.speech_note() is None
    assert not store.speech_current(eligible.id)
    assert all(not n.speak for n in latest if n.audience == "local")


def test_all_activity_consent_sources_are_tombstoned_together(life):
    store, _ = life
    e1 = store.append_event("desktop.activity", "a", "observed", "A")
    e2 = store.append_event("desktop.activity", "b", "observed", "B")
    assert store.commit(store.snapshot(), thought("both", e1, e2, activity="walk"))
    store.revoke_producer("desktop.activity")
    store.append_event("desktop.activity", "b", "observed", "B")
    assert store.snapshot().notes == []
    assert not any(e.producer == "desktop.activity" for e in store.snapshot().events)


def test_pending_renderer_execution_survives_as_unknown_and_receipts_do_not_cross(life):
    store, _ = life
    original = store.snapshot()
    assert store.commit(original, thought("observe", original.board.event_id, activity="observe"))
    first = store.presentation_note()
    assert store.claim_activity(first.id, "first")
    recovered = MindStore(store.path, clock=store.clock)
    assert recovered.execution_status("first") == "unknown"
    assert not recovered.claim_activity(first.id, "second")
    assert recovered.commit(recovered.snapshot(), thought("sit", original.board.event_id, activity="sit"))
    second = recovered.presentation_note()
    assert recovered.claim_activity(second.id, "new")
    assert recovered.record_execution_result("first", "observe", "completed")
    assert recovered.execution_status("new") == "unknown"
    assert not recovered.record_execution_result("new", "observe", "completed")


def test_invalidated_proposal_cannot_reenable_late_output(life):
    store, _ = life
    origin = store.append_event("user", "share", "art", "shared painting", audience="shareable")
    n = NoteDraft(text="色がきれい！", speak=True, audience="shareable", links=[origin])
    assert store.commit(store.snapshot(), ThoughtDraft(note=n))
    note = store.speech_note()
    assert store.claim_speech(note.id, "pending")
    store.revoke("user", "share")
    assert not store.speech_current(note.id)
    assert store.record_execution_result("pending", "speak", "interrupted", channel="speech")
    assert not any(e.kind == "speech.result" for e in store.snapshot().events)


def test_most_recent_board_reason_is_tied_to_receipt_after_user_edit_or_retraction(life):
    store, _ = life
    initial = store.snapshot()
    assert store.commit(initial, thought("first", initial.board.event_id, sort=["sea", "forest", "moon"]))
    assert store.apply_board_effects() == 1
    private = store.append_event("user", "painting", "shared", "personal drawing")
    assert store.commit(store.snapshot(), thought("second", private, sort=["forest", "sea", "moon"], version=2))
    assert store.apply_board_effects() == 1
    store.edit_board(3, ["moon", "forest", "sea"], "user-final")
    board, receipt, origin = store.last_board_reason()
    assert board.version == 4 and board.last_editor == "user"
    assert json.loads(receipt.text)["version"] == 3 and origin.text == "second"
    store.revoke("user", "painting")
    board, receipt, origin = store.last_board_reason()
    assert json.loads(receipt.text)["version"] == 3 and origin is None


def test_new_evidence_recalls_old_thread_and_withdrawal_erases_search_terms(life):
    store, now = life
    early = store.append_event("user", "private-stone", "delivered", "秘密の翡翠の石")
    assert store.commit(store.snapshot(), thought("翡翠の屈折を調べたい。", early))
    old_id = store.snapshot().focus
    for count in range(24):
        now[0] += 100
        seen = store.snapshot()
        # Independent thoughts have independent input lineage.
        shown = seen.model_copy(update={"notes": [], "events": [e for e in seen.events if e.id == seen.board.event_id]})
        assert store.commit(shown, thought(f"休憩してから散歩したい {count}", seen.board.event_id))
    store.append_event("user", "stone-again", "delivered", "そういえば翡翠の屈折はどうなった？")
    assert any(n.id == old_id for n in store.snapshot().notes)
    store.revoke("user", "private-stone")
    assert not any(n.id == old_id for n in store.snapshot().notes)
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT COUNT(*) FROM note_terms WHERE term='翡翠'").fetchone()[0] == 0


def test_independent_revisit_survives_new_focus_and_is_consumed_once(life):
    from services.mind.deliberation import build_context

    store, now = life
    a = store.snapshot()
    assert store.commit(a, thought("光の形を後で確かめたい。", a.board.event_id))
    first = store.snapshot().focus
    now[0] += 10
    event = store.append_event("desktop.dialogue", "trip", "dialogue.delivered", "旅の話。")
    b = store.snapshot()
    day = thought("旅の話は明日続きを考えよう。", event).model_copy(update={"revisit_after": 86400.})
    assert store.commit(b, day)
    assert store.snapshot().next_wake == now[0] + 80
    now[0] += 80
    reopened = MindStore(store.path, clock=store.clock)
    ctx = build_context(reopened.snapshot(), now[0], {})
    assert ctx.refs[ctx.request["revisit"]] == first
    assert reopened.commit(ctx.snapshot, ThoughtDraft(revisit_after=86400.))
    after = reopened.snapshot()
    assert after.revisit is None and after.next_wake == now[0] + 86400 - 80


def test_recalled_note_hydrates_original_user_evidence_until_withdrawn(life):
    from services.mind.deliberation import build_context

    store, now = life
    original = store.append_event("desktop.dialogue", "report", "dialogue.delivered", "私は左から見た。")
    assert store.commit(store.snapshot(), thought("位置による違いがあるかもしれない。", original))
    for index in range(12):
        store.append_event("desktop", str(index), "idle.finished")
    assert store.commit(store.snapshot(), ThoughtDraft())
    now[0] += 90
    ctx = build_context(store.snapshot(), now[0], {})
    rows = {row["id"]: row for row in ctx.request["sources"]}
    note = rows[ctx.request["revisit"]]
    assert [(rows[ref]["speaker"], rows[ref]["text"]) for ref in note["links"]] == [
        ("user", "私は左から見た。")]
    store.revoke("desktop.dialogue", "report")
    assert not store.commit(ctx.snapshot, ThoughtDraft())
    ctx = build_context(store.snapshot(), now[0], {})
    assert original not in ctx.refs.values() and not ctx.snapshot.notes


def test_v3_backfill_respects_cursor_and_pending_deadlines(life):
    store, now = life
    a = store.snapshot()
    store.commit(a, thought("考える。", a.board.event_id))
    unseen = store.append_event("desktop.dialogue", "new", "dialogue.delivered", "続き。")
    with sqlite3.connect(store.path) as db:
        db.execute("DROP INDEX mind_pending_revisit")
        db.execute("DROP INDEX mind_unreviewed_events")
        db.execute("ALTER TABLE notes DROP COLUMN revisited")
        db.execute("ALTER TABLE notes DROP COLUMN emotion")
        db.execute("ALTER TABLE events DROP COLUMN reviewed")
        db.execute("UPDATE mind_state SET next_wake=?", (now[0] + 86400,))
        db.execute("PRAGMA user_version=3")
    recovered = MindStore(store.path, clock=store.clock).snapshot()
    assert recovered.notes[0].emotion == "neutral"
    assert recovered.pending_events == [unseen]
    assert recovered.next_wake == now[0] + 90
