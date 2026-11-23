"""Durable sends use only live, owner-bound graph capture handles."""
import asyncio
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.core.chatbot.conversation import ConversationSessionBuffer
from services.core.chatbot.delivery import DeliveryLedger
from services.core.chatbot.outbox import DeliveryOutbox
from packages.protocol.contracts.identity import PlatformIdentity
from packages.protocol.contracts.memory import RetrievedMemory
from packages.plugins.memory.answer_delivery import bind_delivered_answer


ALICE = PlatformIdentity("test", "alice")
BOB = PlatformIdentity("test", "bob")


def outcome(*, enqueue_failure=False, fanout_failure=False, deferred=False):
    result = {"status": "enqueue_failed"} if enqueue_failure else {
        "lanes": {"l1": {"status": "fanout_pending"} if fanout_failure else "queued",
                  "association": "queued"}}
    return {"status": "recorded", "domains": [
        {"result": result, "background": {"status": "deferred_old_snapshot" if deferred else "disabled"}}
    ]}


class CapturingMemory:
    backend_name = "sennmem"

    def __init__(self, outcomes):
        self.record_answer = AsyncMock(side_effect=outcomes)

    bind_delivered_answer = bind_delivered_answer


def outbox(path, memory):
    return DeliveryOutbox(DeliveryLedger(path), SimpleNamespace(sessions=ConversationSessionBuffer()), None, memory)


def prepare(box, capture):
    retrieved = RetrievedMemory("not serialized", {"debug": "not serialized"}, _answer_captures=(capture,))
    reply = SimpleNamespace(memory=retrieved, text="Final guarded answer.")
    payload = box.ledger.payload(ALICE, "room", "Question", reply.text, commit=True)
    row = box.prepare_reply(payload, reply, [], identity=ALICE,
                            source_user_text="Question", remember_user_text=True)
    assert row["answer_status"] == "pending"
    assert not {"debug", "_answer_captures"} & json.loads(row["payload"]).keys()
    assert "not serialized" not in row["payload"]
    return row


@pytest.mark.parametrize("initial_result", [
    outcome(enqueue_failure=True), outcome(fanout_failure=True), OSError("temporary failure"),
])
def test_retry_repairs_queue_with_original_capture_without_resending(tmp_path, initial_result):
    async def run():
        memory = CapturingMemory([initial_result, outcome(deferred=True)])
        capture = object()
        box = outbox(tmp_path / "outbox.sqlite", memory)
        try:
            row = prepare(box, capture)
            send = AsyncMock()
            assert await box.deliver(row, send)
            assert box.ledger.get(row["id"])["state"] == "delivered"
            assert box.ledger.get(row["id"])["answer_status"] == "pending"
            await asyncio.gather(box.commit(row), box.commit(row))
            saved = box.ledger.get(row["id"])
            assert (saved["state"], saved["answer_status"]) == ("committed", "recorded_background_deferred")
            assert await box.deliver(saved, send)
            send.assert_awaited_once_with("Final guarded answer.")
            assert memory.record_answer.await_count == 2
            for call in memory.record_answer.await_args_list:
                identity, memory_view, answer = call.args
                assert identity == ALICE and answer == "Final guarded answer."
                assert memory_view._answer_captures == (capture,) and memory_view.raw_result == {}
        finally:
            box.ledger.close()
    asyncio.run(run())


def test_restart_skips_a_lost_capture_without_using_a_new_store(tmp_path):
    path = tmp_path / "outbox.sqlite"
    old_memory = CapturingMemory([])
    box = outbox(path, old_memory)
    row = prepare(box, object())
    box.ledger.transition(row["id"], "prepared", "sending")
    box.ledger.transition(row["id"], "sending", "delivered")
    box.ledger.close()
    new_memory = CapturingMemory([])
    recovered = outbox(path, new_memory)
    try:
        asyncio.run(recovered.commit(row))
        saved = recovered.ledger.get(row["id"])
        assert (saved["state"], saved["answer_status"]) == ("committed", "skipped_no_live_receipt")
        old_memory.record_answer.assert_not_awaited()
        new_memory.record_answer.assert_not_awaited()
    finally:
        recovered.ledger.close()


def test_recovery_rechecks_authorization_and_preserves_acknowledged_send(tmp_path):
    memory = CapturingMemory([PermissionError("access revoked")])
    box = outbox(tmp_path / "outbox.sqlite", memory)
    try:
        row = prepare(box, object())
        assert asyncio.run(box.deliver(row, AsyncMock()))
        saved = box.ledger.get(row["id"])
        assert (saved["state"], saved["answer_status"]) == ("committed", "skipped_authorization")
    finally:
        box.ledger.close()


def test_legacy_rows_remain_readable_and_uncertain_sends_never_record(tmp_path):
    path = tmp_path / "old.sqlite"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE delivery(id TEXT PRIMARY KEY, state TEXT, payload TEXT, updated REAL)")
        db.execute("INSERT INTO delivery VALUES ('old','committed','{}',1)")
    memory = CapturingMemory([])
    box = outbox(path, memory)
    try:
        assert box.ledger.get("old")["answer_status"] is None
        row = prepare(box, object())
        with pytest.raises(OSError):
            asyncio.run(box.deliver(row, AsyncMock(side_effect=OSError("uncertain send"))))
        saved = box.ledger.get(row["id"])
        assert (saved["state"], saved["answer_status"]) == ("delivery_uncertain", "skipped_delivery_uncertain")
        memory.record_answer.assert_not_awaited()
    finally:
        box.ledger.close()


def test_capture_rejects_rebound_owner_or_text_and_cannot_be_created_from_raw_metadata():
    memory = CapturingMemory([])
    forged = RetrievedMemory("", {"_answer_captures": ["forged"]})
    assert memory.bind_delivered_answer(ALICE, forged, "Final") is None
    callback = memory.bind_delivered_answer(ALICE, RetrievedMemory("", _answer_captures=(object(),)), "Final")
    for owner, text in [(ALICE, "Draft"), (BOB, "Final")]:
        with pytest.raises(PermissionError):
            asyncio.run(callback(owner, text))
    memory.record_answer.assert_not_awaited()


def test_authorized_native_recall_reaches_both_growth_queues_after_delivery(tmp_path, monkeypatch):
    from pathlib import Path
    from packages.protocol.contracts.memory import MemoryRoute
    from packages.plugins.memory import create_memory_backend
    from packages.plugins.memory.src.sennmem.answer_capture import AnswerCapture
    from packages.plugins.memory.src.sennmem.answer_growth import AnswerEventStore, AnswerGrowthCoordinator, GrowthQueue
    from packages.plugins.memory.src.sennmem.cli import main

    example = Path(__file__).resolve().parents[2] / "packages/plugins/memory/examples/two_layer_memory.json"
    main(["import", "--db", str(tmp_path / "source.sqlite"), "--input", str(example)])
    registry = tmp_path / "domains.toml"
    registry.write_text('version = 1\n[storage]\nuser_database_dir = "users"\n'
                        'common_database_path = "common.sqlite"\n[[knowledge_base]]\n'
                        'id = "source"\npath = "source.sqlite"\nreaders = ["test:alice"]\n')
    monkeypatch.setenv("SENNMEM_DOMAINS_CONFIG", str(registry))
    monkeypatch.setenv("SENNMEM_MEMORY_MODE", "baseline")
    monkeypatch.setenv("AEVNEMA_DIALOG_DIR", str(tmp_path / "dialog"))
    # This test exercises the real source-capture/queue path without loading a model.
    monkeypatch.setattr("packages.plugins.memory.src.sennmem.pq16.select_seeds",
                        lambda store, *args, **kwargs: {store.index_nodes()[0].id: 1.0})
    events = AnswerEventStore(tmp_path / "answers.sqlite")
    l1 = GrowthQueue(tmp_path / "l1.sqlite", lane="l1")
    associations = GrowthQueue(tmp_path / "association.sqlite", lane="association")
    capture = AnswerCapture(tmp_path / "captures.sqlite", AnswerGrowthCoordinator(events, l1, associations))
    memory = create_memory_backend(tmp_path)
    monkeypatch.setattr(memory.graph, "_runtime", lambda source: {
        "domain": "knowledge:source", "answer_capture": capture,
    })

    async def run():
        await memory.initialize()
        box = outbox(tmp_path / "delivery.sqlite", memory)
        try:
            recalled = await memory.recall(ALICE, "Which sample?", MemoryRoute(False, False, True, "test"),
                                          knowledge_bases=("source",), session_id="room")
            assert recalled._answer_captures
            reply = SimpleNamespace(text="Confirmed source answer.", memory=recalled,
                                    memory_recorded_at="2026-10-04T12:00:00+09:00")
            payload = box.ledger.payload(ALICE, "room", "Which sample?", reply.text, commit=True)
            row = box.prepare_reply(payload, reply, [], identity=ALICE,
                                    source_user_text="Which sample?", remember_user_text=True)
            assert list(events.events()) == []
            send = AsyncMock()
            assert await box.deliver(row, send)
            assert box.ledger.get(row["id"])["answer_status"] == "recorded"
            await box.commit(row)
            (event,) = events.events()
            assert event.answer == reply.text
            assert l1.event(event.id).id == associations.event(event.id).id == event.id
            send.assert_awaited_once_with(reply.text)
        finally:
            box.ledger.close()
            await memory.close()

    asyncio.run(run())
