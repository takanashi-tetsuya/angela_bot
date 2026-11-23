"""Runtime serialization around real role-state/delivery SQLite, no model I/O."""
from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest

from services.core.chatbot.chat_service import ConversationCoordinator
from services.core.chatbot.delivery import DeliveryLedger
from services.core.chatbot.event_dedup import PersistentEventDeduplicator
from packages.plugins.psychology import RoleStateStore
from services.core.chatbot.reply_notices import is_known_failure_notice
from services.core.chatbot.runtime import AdapterRuntime
from packages.plugins.psychology import PlanPayload, SocialPlan
from services.core.chatbot.llm.user_settings import UserModelSettingsStore
from packages.protocol.contracts.memory import RetrievedMemory
from services.core.chatbot.conversation import ConversationJournal, ConversationSessionBuffer
from packages.protocol.contracts.identity import PlatformIdentity


ALICE = PlatformIdentity("test", "alice")
BOB = PlatformIdentity("test", "bob")
PERSONA = "Fictional actor; distinguish subjective reactions from user facts."


class Memory:
    backend_name = "sennmem"
    storage_identity = "offline-memory-store"

    def __init__(self):
        self.commits = []

    async def recall(self, *args, **kwargs):
        return RetrievedMemory("", {"backend": "sennmem", "memories": []})

    async def commit_delivered_exchange(self, identity, user, reply, **kwargs):
        self.commits.append((identity.key, user, reply))

    async def close(self):
        pass


class Planner:
    def __init__(self):
        self.calls = []

    async def plan(self, **kwargs):
        self.calls.append(kwargs)
        current = kwargs["messages"][-1]
        prior = kwargs.get("previous_role_state")
        hint = f"Reaction to {current.content}; previous reaction: {prior['hint'] if prior else 'none'}."
        return SocialPlan("ready", PlanPayload(hint="", relationship_update=hint, refs=["T1"]),
                          source_map={"T1": "turn:" + current.message_id})


class Writer:
    def __init__(self):
        self.calls = []

    async def generate_response(self, **kwargs):
        self.calls.append(kwargs)
        return "Reply to " + kwargs["messages"][-1].content


def runtime_at(path, *, ledger=True, role_state=True):
    memory, planner, writer = Memory(), Planner(), Writer()
    store = RoleStateStore(path / "role.sqlite", is_failure_notice=is_known_failure_notice) if role_state else None
    journal = ConversationJournal(path / "journal", batch_exchanges=1)
    coordinator = ConversationCoordinator(
        chat_engine=writer, memory_system=memory, sessions=ConversationSessionBuffer(),
        journal=journal, system_prompt_factory=lambda context: PERSONA + context,
        persona_prompt_factory=lambda: PERSONA,
        social_reasoner=planner if role_state else None, role_state_store=store)
    runtime = AdapterRuntime(memory=memory, journal=journal, ingestion_worker=None, growth_worker=None,
        model_settings_store=UserModelSettingsStore(path / "settings.json"), coordinator=coordinator,
        vision_engine=writer, semaphore=asyncio.Semaphore(4),
        event_deduplicator=PersistentEventDeduplicator(path / "events.sqlite"),
        delivery_ledger=DeliveryLedger(path / "delivery.sqlite") if ledger else None)
    return runtime, planner, writer, store, memory


async def cleanup(runtime, tasks):
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await runtime.close()


@pytest.mark.parametrize("ledger", [False, True])
def test_same_user_different_sessions_plan_after_delivery_and_keep_both_reactions(tmp_path, ledger):
    async def check():
        runtime, planner, _, store, memory = runtime_at(tmp_path, ledger=ledger)
        first_sending, release_first, second_started = asyncio.Event(), asyncio.Event(), asyncio.Event()
        sent, tasks = [], []
        async def send_first(text):
            first_sending.set()
            await release_first.wait()
            sent.append(text)
        async def send_second(text):
            sent.append(text)
        async def second():
            second_started.set()
            return await runtime.process_message(identity=ALICE, text="second", conversation_key="room-b",
                                                 send_text=send_second)
        try:
            tasks.append(asyncio.create_task(runtime.process_message(identity=ALICE, text="first",
                conversation_key="room-a", send_text=send_first)))
            await asyncio.wait_for(first_sending.wait(), 2)
            assert store.read(ALICE, PERSONA).revision == 0
            tasks.append(asyncio.create_task(second()))
            await second_started.wait()
            await asyncio.sleep(0)  # Give the second task a scheduler turn, not a timing-based delay.
            assert len(planner.calls) == 1 and not tasks[1].done()
            release_first.set()
            assert await asyncio.wait_for(asyncio.gather(*tasks), 2) == [True, True]
            assert sent == ["Reply to first", "Reply to second"]
            assert planner.calls[0]["previous_role_state"] is None
            prior = planner.calls[1]["previous_role_state"]
            assert prior["revision"] == 1 and "Reaction to first" in prior["hint"]
            assert prior["last_real_exchange"] == {"user": "first", "assistant": "Reply to first"}
            current = store.read(ALICE, PERSONA)
            assert current.revision == 2 and "Reaction to second" in current.hint
            assert "Reaction to first" in current.hint
            assert len(memory.commits) == 2
            with sqlite3.connect(store.path) as db:
                assert db.execute("SELECT outcome FROM role_state_event").fetchall() == [("applied",), ("applied",)]
        finally:
            await cleanup(runtime, tasks)
    asyncio.run(check())


def test_different_users_can_finish_while_first_user_is_blocked_sending(tmp_path):
    async def check():
        runtime, planner, _, store, _ = runtime_at(tmp_path)
        sending, release = asyncio.Event(), asyncio.Event()
        tasks = []
        async def block(text):
            sending.set()
            await release.wait()
        async def send(text):
            pass
        try:
            tasks.append(asyncio.create_task(runtime.process_message(identity=ALICE, text="alice",
                conversation_key="alice-room", send_text=block)))
            await asyncio.wait_for(sending.wait(), 2)
            assert await asyncio.wait_for(runtime.process_message(identity=BOB, text="bob",
                conversation_key="bob-room", send_text=send), 2)
            assert len(planner.calls) == 2
            assert store.read(ALICE, PERSONA).revision == 0
            assert store.read(BOB, PERSONA).revision == 1
            assert not tasks[0].done()
            release.set()
            assert await asyncio.wait_for(tasks[0], 2)
            assert store.read(ALICE, PERSONA).revision == 1
        finally:
            await cleanup(runtime, tasks)
    asyncio.run(check())


def test_cancelling_send_releases_user_and_conversation_locks_for_waiting_session(tmp_path):
    async def check():
        runtime, planner, _, store, _ = runtime_at(tmp_path)
        sending, second_started = asyncio.Event(), asyncio.Event()
        tasks = []
        async def block(text):
            sending.set()
            await asyncio.Future()
        async def send(text):
            pass
        async def second():
            second_started.set()
            return await runtime.process_message(identity=ALICE, text="second", conversation_key="room-b",
                                                 send_text=send)
        try:
            tasks.append(asyncio.create_task(runtime.process_message(identity=ALICE, text="cancelled",
                conversation_key="room-a", send_text=block)))
            await asyncio.wait_for(sending.wait(), 2)
            tasks.append(asyncio.create_task(second()))
            await second_started.wait()
            await asyncio.sleep(0)
            assert len(planner.calls) == 1
            tasks[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await tasks[0]
            assert await asyncio.wait_for(tasks[1], 2)
            assert planner.calls[1]["previous_role_state"] is None
            assert store.read(ALICE, PERSONA).revision == 1
            assert store.read(ALICE, PERSONA).last_user_text == "second"
            assert not runtime._role_state_locks[ALICE.key].locked()
            assert not runtime._delivery_locks["room-a"].locked()
            assert not runtime._delivery_locks["room-b"].locked()
        finally:
            await cleanup(runtime, tasks)
    asyncio.run(check())


@pytest.mark.parametrize("same_room", [False, True])
def test_without_role_state_legacy_lock_remains_conversation_scoped(tmp_path, same_room):
    async def check():
        runtime, _, writer, _, _ = runtime_at(tmp_path, role_state=False)
        sending, release, second_started = asyncio.Event(), asyncio.Event(), asyncio.Event()
        tasks = []
        async def block(text):
            sending.set()
            await release.wait()
        async def send(text):
            pass
        async def second():
            second_started.set()
            return await runtime.process_message(identity=ALICE, text="second",
                conversation_key="room-a" if same_room else "room-b", send_text=send)
        try:
            tasks.append(asyncio.create_task(runtime.process_message(identity=ALICE, text="first",
                conversation_key="room-a", send_text=block)))
            await asyncio.wait_for(sending.wait(), 2)
            tasks.append(asyncio.create_task(second()))
            await second_started.wait()
            await asyncio.sleep(0)
            if same_room:
                assert len(writer.calls) == 1 and not tasks[1].done()
            else:
                assert await asyncio.wait_for(tasks[1], 2)
                assert len(writer.calls) == 2 and not tasks[0].done()
            assert runtime._role_state_locks == {}
            release.set()
            assert await asyncio.wait_for(asyncio.gather(*tasks), 2) == [True, True]
        finally:
            await cleanup(runtime, tasks)
    asyncio.run(check())


def test_delivered_exchange_stays_in_history_when_role_commit_fails_and_retry_is_idempotent(tmp_path, monkeypatch):
    async def check():
        runtime, _, writer, store, memory = runtime_at(tmp_path)
        original_commit = store.commit
        calls, sent = [], []
        def fail_once(*args, **kwargs):
            calls.append(kwargs["delivery_id"])
            if len(calls) == 1:
                raise sqlite3.OperationalError("temporary role database lock")
            return original_commit(*args, **kwargs)
        monkeypatch.setattr(store, "commit", fail_once)
        async def send(text):
            sent.append(text)
        try:
            assert await runtime.process_message(identity=ALICE, text="first", conversation_key="room",
                                                 send_text=send)
            row = runtime.delivery_ledger.db.execute("SELECT * FROM delivery").fetchone()
            assert row["state"] == "delivered" and store.read(ALICE, PERSONA).revision == 0
            history = runtime.coordinator.sessions.get("room")
            assert [(turn.role, turn.content) for turn in history] == [
                ("user", "first"), ("assistant", "Reply to first")]
            assert history[0].source_user_text == "first"
            assert json.loads(row["payload"])["source_user_text"] == "first"
            assert memory.commits == []
            await runtime.retry_delivery_commits()
            await runtime.retry_delivery_commits()
            assert runtime.delivery_ledger.get(row["id"])["state"] == "committed"
            assert store.read(ALICE, PERSONA).revision == 1
            assert runtime.coordinator.sessions.get("room") == history
            assert calls == [row["id"], row["id"]]
            assert len(memory.commits) == 1 and len(writer.calls) == 1
            assert sent == ["Reply to first"]
        finally:
            await runtime.close()
    asyncio.run(check())
