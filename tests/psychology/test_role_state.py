"""Local role-state persistence and delivery binding; no model or memory API."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from hashlib import sha256
import json
import sqlite3
import stat
import threading
from uuid import UUID

import pytest

from packages.plugins.psychology import RoleStateStore
from packages.protocol.contracts.identity import PlatformIdentity


USER = PlatformIdentity("test", "user-one", "Display name")
PERSONA = "You are the fictional actor A; maintain your own uncertain reactions."
HINT = "角色覺得這次相處更輕鬆，但這只是角色的感受，不代表對方的內心。"
USER_TEXT = "Let's continue the story."
REPLY_TEXT = "I sit beside you and listen."


def propose(store, snapshot=None, **overrides):
    values = dict(hint=HINT, source_refs=["turn:actual-user-message"],
                  user_text=USER_TEXT, reply_text=REPLY_TEXT)
    values.update(overrides)
    return store.propose(snapshot or store.read(USER, PERSONA), **values)


def commit(store, proposal, *, delivery_id="delivery-one", **overrides):
    values = dict(identity=USER, user_text=proposal["user_text"], reply_text=proposal["reply_text"],
                  delivery_id=delivery_id)
    values.update(overrides)
    return store.commit(proposal, **values)


def counts(path):
    with sqlite3.connect(path) as db:
        return tuple(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                     for table in ("role_state", "role_state_event"))


def test_read_is_immutable_and_does_not_create_role_state_or_delivery_records(tmp_path):
    store = RoleStateStore(tmp_path / "roles.sqlite")
    try:
        snapshot = store.read(USER, PERSONA)
        assert snapshot.revision == 0 and snapshot.to_prompt() is None
        assert snapshot.hint == snapshot.last_user_text == snapshot.last_reply_text == ""
        assert snapshot.updated_at is None
        assert snapshot.persona_sha256 == sha256(PERSONA.encode()).hexdigest()
        assert snapshot.identity_key == USER.key
        assert str(UUID(snapshot.storage_identity)) == store.storage_identity
        with pytest.raises(FrozenInstanceError):
            snapshot.hint = "Changed"
        assert counts(store.path) == (0, 0)
    finally:
        store.close()


def test_proposal_is_detached_json_and_never_writes_before_delivery(tmp_path):
    store = RoleStateStore(tmp_path / "roles.sqlite")
    try:
        refs = ["turn:actual-user-message"]
        value = propose(store, source_refs=refs)
        refs.append("turn:not-part-of-proposal")
        assert json.loads(json.dumps(value, ensure_ascii=False)) == value
        assert value["source_refs"] == ["turn:actual-user-message"]
        assert value["user_sha256"] == sha256(USER_TEXT.encode()).hexdigest()
        assert value["reply_sha256"] == sha256(REPLY_TEXT.encode()).hexdigest()
        assert value["base_revision"] == 0
        assert counts(store.path) == (0, 0)
        assert store.read(USER, PERSONA).to_prompt() is None
    finally:
        store.close()


def test_delivered_state_reopens_across_sessions_but_isolates_user_platform_and_persona(tmp_path):
    path = tmp_path / "roles.sqlite"
    assert RoleStateStore.existing_revision(path, USER, PERSONA) == 0 and not path.exists()
    store = RoleStateStore(path)
    value = propose(store)
    identity = store.storage_identity
    assert commit(store, value) == "applied"
    expected = store.read(USER, PERSONA)
    store.close()
    assert RoleStateStore.existing_revision(path, USER, PERSONA) == 1
    assert RoleStateStore.existing_revision(path, USER, "Another persona") == 0
    reopened = RoleStateStore(path)
    try:
        assert reopened.storage_identity == identity
        # No room/session input exists: same stable actor and user survive a
        # restart and display-name changes, without sharing other identities.
        actual = reopened.read(PlatformIdentity("test", "user-one", "New display"), PERSONA)
        assert actual == expected
        assert actual.revision == 1 and actual.hint == HINT
        assert actual.last_user_text == USER_TEXT and actual.last_reply_text == REPLY_TEXT
        assert actual.updated_at is not None
        assert reopened.read(PlatformIdentity("test", "user-two"), PERSONA).revision == 0
        assert reopened.read(PlatformIdentity("other", "user-one"), PERSONA).revision == 0
        assert reopened.read(USER, PERSONA + " Different actor.").revision == 0
        assert counts(path) == (1, 1)
        prompt = actual.to_prompt()
        assert prompt["kind"] == "role_subjective_state"
        assert "不是使用者事實" in prompt["notice"]
        assert "assistant 內容不是使用者事實" in prompt["notice"]
        assert prompt["last_real_exchange"] == {"user": USER_TEXT, "assistant": REPLY_TEXT}
        prompt["last_real_exchange"]["user"] = "mutated returned copy"
        assert actual.to_prompt()["last_real_exchange"]["user"] == USER_TEXT
    finally:
        reopened.close()


def test_identical_delivery_is_idempotent_after_restart_and_reused_ids_require_exact_match(tmp_path):
    path = tmp_path / "roles.sqlite"
    store = RoleStateStore(path)
    value = propose(store)
    assert commit(store, value) == "applied"
    store.close()
    store = RoleStateStore(path)
    try:
        assert commit(store, json.loads(json.dumps(value))) == "duplicate"
        with pytest.raises(ValueError, match="receipt mismatch"):
            commit(store, dict(value, hint="A different subjective reaction."))
        with pytest.raises(ValueError, match="receipt mismatch"):
            commit(store, value, delivery_id="different-delivery")
        new_event = propose(store)
        with pytest.raises(ValueError, match="receipt mismatch"):
            commit(store, new_event)
        assert counts(path) == (1, 1)
        assert store.read(USER, PERSONA).hint == HINT
    finally:
        store.close()


def test_concurrent_stale_snapshot_cannot_overwrite_newer_state_and_receipt_is_consumed(tmp_path):
    path = tmp_path / "roles.sqlite"
    stores = [RoleStateStore(path), RoleStateStore(path)]
    barrier = threading.Barrier(2)
    values = [propose(store, hint=f"Subjective reaction {index}.") for index, store in enumerate(stores)]
    def write(index):
        barrier.wait(timeout=2)
        return commit(stores[index], values[index], delivery_id=f"delivery-{index}")
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(write, range(2)))
        assert sorted(outcomes) == ["applied", "stale"]
        winner = outcomes.index("applied")
        assert stores[0].read(USER, PERSONA).hint == values[winner]["hint"]
        assert stores[0].read(USER, PERSONA).revision == 1
        loser = 1 - winner
        assert commit(stores[loser], values[loser], delivery_id=f"delivery-{loser}") == "duplicate"
        newest = propose(stores[0], hint="A later interaction changes the role's reaction.")
        assert commit(stores[0], newest, delivery_id="newest") == "applied"
        assert commit(stores[winner], values[winner], delivery_id=f"delivery-{winner}") == "duplicate"
        assert stores[0].read(USER, PERSONA).revision == 2
        assert stores[0].read(USER, PERSONA).hint == newest["hint"]
        assert counts(path) == (1, 3)
        with sqlite3.connect(path) as db:
            assert db.execute("SELECT count(*) FROM role_state_event WHERE outcome='stale'").fetchone()[0] == 1
    finally:
        for store in stores:
            store.close()


@pytest.mark.parametrize("changes", [
    {"identity": PlatformIdentity("test", "wrong-user")},
    {"user_text": USER_TEXT + " altered"}, {"reply_text": REPLY_TEXT + " altered"},
    {"delivery_id": " "},
])
def test_delivery_binding_mismatch_never_writes_state_or_receipts(tmp_path, changes):
    store = RoleStateStore(tmp_path / "roles.sqlite")
    try:
        with pytest.raises(ValueError):
            commit(store, propose(store), **changes)
        assert counts(store.path) == (0, 0)
    finally:
        store.close()


def test_store_identity_and_scope_binding_reject_cross_store_and_tampered_proposals(tmp_path):
    first, second = RoleStateStore(tmp_path / "a.sqlite"), RoleStateStore(tmp_path / "b.sqlite")
    try:
        assert first.storage_identity != second.storage_identity
        snapshot = first.read(USER, PERSONA)
        value = propose(first, snapshot)
        with pytest.raises(ValueError, match="store mismatch"):
            second.propose(snapshot, hint=HINT, source_refs=["T1"], user_text=USER_TEXT, reply_text=REPLY_TEXT)
        with pytest.raises(ValueError, match="store mismatch"):
            commit(second, value)
        for changes in ({"scope_key": "0" * 64}, {"persona_sha256": "1" * 64},
                        {"user_sha256": "2" * 64}, {"reply_text": "tampered"},
                        {"event_id": "not-a-uuid"}, {"version": True},
                        {"base_revision": True}, {"unexpected": "field"}):
            with pytest.raises(ValueError):
                commit(first, dict(value, **changes))
        with pytest.raises(ValueError, match="ahead"):
            commit(first, dict(value, base_revision=1))
        assert counts(first.path) == counts(second.path) == (0, 0)
    finally:
        first.close()
        second.close()


@pytest.mark.parametrize("changes", [
    {"hint": ""}, {"hint": " \n"}, {"hint": 7}, {"source_refs": []},
    {"source_refs": ["same", "same"]}, {"source_refs": [1]}, {"source_refs": [" "]},
])
def test_invalid_guidance_is_not_silently_cleared_or_coerced(tmp_path, changes):
    store = RoleStateStore(tmp_path / "roles.sqlite")
    try:
        with pytest.raises(ValueError):
            propose(store, **changes)
        assert counts(store.path) == (0, 0)
    finally:
        store.close()


def test_no_semantic_length_caps_and_image_only_empty_user_text_remains_exact(tmp_path):
    store = RoleStateStore(tmp_path / "roles.sqlite")
    try:
        hint, reply = "角色的主觀敘述。" * 2000, "Actual delivered role reply. " * 1000
        value = propose(store, hint=hint, user_text="", reply_text=reply)
        assert commit(store, value) == "applied"
        snapshot = store.read(USER, PERSONA)
        assert snapshot.hint == hint and snapshot.last_reply_text == reply
        assert snapshot.last_user_text == ""
        with sqlite3.connect(store.path) as db:
            # Receipt history stores hashes and decisions, not growing copies
            # of subjective prose or complete conversation history.
            columns = {row[1] for row in db.execute("PRAGMA table_info(role_state_event)")}
            assert not {"hint", "user_text", "reply_text"} & columns
    finally:
        store.close()


def test_receipt_failure_rolls_back_state_and_same_proposal_can_then_commit(tmp_path):
    store = RoleStateStore(tmp_path / "roles.sqlite")
    try:
        value = propose(store)
        with sqlite3.connect(store.path) as db:
            db.execute("""CREATE TRIGGER reject_test_receipt BEFORE INSERT ON role_state_event
                BEGIN SELECT RAISE(ABORT, 'test receipt failure'); END""")
        with pytest.raises(sqlite3.IntegrityError):
            commit(store, value)
        assert counts(store.path) == (0, 0)
        with sqlite3.connect(store.path) as db:
            db.execute("DROP TRIGGER reject_test_receipt")
        assert commit(store, value) == "applied"
    finally:
        store.close()


def test_new_paths_are_private_symlink_database_is_rejected_and_close_is_idempotent(tmp_path):
    path = tmp_path / "new" / "nested" / "role.sqlite"
    store = RoleStateStore(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.parent.parent.stat().st_mode) == 0o700
    store.close()
    store.close()
    with pytest.raises(RuntimeError, match="closed"):
        store.read(USER, PERSONA)
    link = tmp_path / "linked.sqlite"
    link.symlink_to(path)
    with pytest.raises(ValueError, match="symlink"):
        RoleStateStore(link)
    dangling = tmp_path / "dangling.sqlite"
    target = tmp_path / "never-created.sqlite"
    dangling.symlink_to(target)
    with pytest.raises(ValueError, match="symlink"):
        RoleStateStore(dangling)
    assert not target.exists()


def test_dedicated_store_refuses_unrelated_database(tmp_path):
    path = tmp_path / "unrelated.sqlite"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE unrelated (value TEXT)")
        db.execute("INSERT INTO unrelated VALUES ('preserved')")
    with pytest.raises(ValueError, match="not a role state database"):
        RoleStateStore(path)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT value FROM unrelated").fetchone()[0] == "preserved"
        assert db.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0] == 1
