"""Exercise the actual runtime factory with local stores and inert providers."""
from __future__ import annotations

import asyncio
import sqlite3
from types import SimpleNamespace

import pytest

from services.core.chatbot import startup
from services.core.chatbot.delivery import DeliveryLedger
from packages.plugins.psychology import PsychologyPlugin, RoleStateStore
from services.core.chatbot.runtime import AdapterRuntime
from packages.protocol.contracts.identity import PlatformIdentity


ALICE = PlatformIdentity("test", "factory-alice")
PERSONA = "An independent fictional character."
HINT = "FACTORY_PRIVATE_STATE: the character feels reassured."


class InertModel:
    async def generate_response(self, *args, **kwargs):
        raise AssertionError("factory smoke must not generate model output")

    async def plan(self, *args, **kwargs):
        raise AssertionError("factory smoke must not invoke planning")


class Memory:
    backend_name = "sennmem-dialog"
    supports_documents = True
    storage_identity = "factory-memory-store"

    def __init__(self):
        self.events = []
        self.commits = []

    async def initialize(self):
        self.events.append("initialize")

    async def close(self):
        self.events.append("close")

    async def commit_delivered_exchange(self, identity, user_text, reply_text, **kwargs):
        self.commits.append((identity.key, user_text, reply_text, kwargs))


def isolate_factory(monkeypatch, root, *, social):
    monkeypatch.setattr(startup, "PROJECT_ROOT", root)
    for name in ("CONVERSATION_INBOX_DIR", "USER_MODEL_SETTINGS_PATH",
                 "ADAPTER_EVENT_DB_PATH", "ADAPTER_DELIVERY_DB_PATH", "AEVNEMA_ROLE_STATE_PATH"):
        monkeypatch.delenv(name, raising=False)
    for name, value in {
        "MEMORY_CONVERSATION_BATCH_EXCHANGES": "1", "MEMORY_CONVERSATION_BATCH_CHARS": "3000",
        "WORKING_MEMORY_WINDOW": "20", "BOT_MAX_CONCURRENCY": "2",
        "ADAPTER_EVENT_TTL_SECONDS": "604800", "ADAPTER_EVENT_LEASE_SECONDS": "900",
        "AEVNEMA_SOCIAL_REASONING": "true" if social else "false",
    }.items():
        monkeypatch.setenv(name, value)
    memories, engine_tasks, planner_inputs = [], [], []
    engines = {task: InertModel() for task in ("chat", "chat_fast", "vision")}
    planner = InertModel() if social else None

    def create_memory(project_root):
        assert project_root == root
        memory = Memory()
        memories.append(memory)
        return memory

    def create_engine(task):
        engine_tasks.append(task)
        return engines[task]

    def create_social(engine, state_path):
        planner_inputs.append(engine)
        assert engine is engines["chat_fast"]
        return PsychologyPlugin(planner, RoleStateStore(state_path)) if social else None

    monkeypatch.setattr(startup, "EngineFactory", SimpleNamespace(create=create_engine))
    monkeypatch.setattr(startup, "get_dynamic_persona_prompt", lambda: PERSONA)
    monkeypatch.setattr(startup, "get_dynamic_system_prompt", lambda context: PERSONA + context)
    async def build():
        return await AdapterRuntime.create(memory_factory=create_memory, psychology_factory=create_social)

    return memories, engine_tasks, planner_inputs, planner, build


def assert_runtime_closed(runtime, memory):
    assert memory.events == ["initialize", "close"]
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        runtime.delivery_ledger.pending_commits()
    with pytest.raises(RuntimeError, match="closed"):
        runtime.event_deduplicator.claim("test", "account", "after-close")


def test_factory_without_social_does_not_create_role_state(tmp_path, monkeypatch):
    memories, engine_tasks, planner_inputs, _, build = isolate_factory(monkeypatch, tmp_path, social=False)
    monkeypatch.setenv("AEVNEMA_ROLE_STATE_PATH", "private/role.sqlite")

    async def check():
        runtime = await build()
        try:
            assert runtime.coordinator.role_state_store is None
            assert runtime.coordinator.social_reasoner is None
            assert memories[0].events == ["initialize"]
            assert not (tmp_path / "private/role.sqlite").exists()
            assert not (tmp_path / "data/role_state.sqlite").exists()
            assert runtime.delivery_ledger.path == tmp_path / "data/adapter_delivery.db"
        finally:
            await runtime.close()
            await runtime.close()  # Runtime owns one close per persistent resource.
        assert_runtime_closed(runtime, memories[0])
        assert engine_tasks == ["chat", "chat_fast", "vision"] and len(planner_inputs) == 1
    asyncio.run(check())


@pytest.mark.parametrize("configured_path", [None, "private/role.sqlite"])
def test_factory_recovers_delivered_role_state_and_reopens_store(tmp_path, monkeypatch, configured_path):
    memories, engine_tasks, planner_inputs, planner, build = isolate_factory(monkeypatch, tmp_path, social=True)
    if configured_path is not None:
        monkeypatch.setenv("AEVNEMA_ROLE_STATE_PATH", configured_path)
    role_path = tmp_path / (configured_path or "data/role_state.sqlite")
    store = RoleStateStore(role_path)
    try:
        storage_identity = store.storage_identity
        proposal = store.propose(store.read(ALICE, PERSONA), hint=HINT,
            source_refs=["turn:delivered"], user_text="Earlier human input", reply_text="Already delivered reply.")
        assert store.read(ALICE, PERSONA).revision == 0
    finally:
        store.close()
    ledger = DeliveryLedger(tmp_path / "data/adapter_delivery.db")
    try:
        payload = ledger.payload(ALICE, "old-room", "Earlier human input", "Already delivered reply.", commit=True)
        payload.update(source_user_text="Earlier human input", memory_user_text="Earlier human input",
            memory_backend=Memory.backend_name, memory_store_identity=Memory.storage_identity,
            memory_recorded_at="2026-10-20T12:00:00+09:00",
            role_state_proposal=proposal, role_state_user_text="Earlier human input")
        row = ledger.prepare(payload, [])
        delivery_id = row["id"]
        ledger.transition(delivery_id, "prepared", "sending")
        ledger.transition(delivery_id, "sending", "delivered")
    finally:
        ledger.close()

    async def check():
        runtime = await build()
        active_store = runtime.coordinator.role_state_store
        try:
            assert isinstance(active_store, RoleStateStore) and active_store.path == role_path
            assert active_store.storage_identity == storage_identity
            assert runtime.coordinator.social_reasoner is planner
            state = active_store.read(ALICE, PERSONA)
            assert state.revision == 1 and state.hint == HINT
            assert state.last_user_text == "Earlier human input"
            assert runtime.delivery_ledger.get(delivery_id)["state"] == "committed"
            assert runtime.delivery_ledger.pending_commits() == []
            turns = runtime.coordinator.sessions.get("old-room")
            assert [turn.content for turn in turns] == ["Earlier human input", "Already delivered reply."]
            assert turns[0].source_user_text == "Earlier human input"
            assert len(memories[0].commits) == 1
            assert memories[0].commits[0][3] == {"delivery_id": delivery_id, "session_id": "old-room",
                                                "recorded_at": "2026-10-20T12:00:00+09:00"}
            assert HINT not in str(memories[0].commits)
            assert all(HINT not in path.read_text() for path in (tmp_path / "data/conversation_inbox").rglob("*.txt"))
        finally:
            await runtime.close()
            await runtime.close()
        assert_runtime_closed(runtime, memories[0])
        with pytest.raises(RuntimeError, match="closed"):
            active_store.read(ALICE, PERSONA)

        reopened = await build()
        reopened_store = reopened.coordinator.role_state_store
        try:
            assert reopened_store.storage_identity == storage_identity
            assert reopened_store.read(ALICE, PERSONA).revision == 1
            assert reopened_store.read(ALICE, PERSONA).hint == HINT
            assert reopened.coordinator.sessions.get("new-room") == []
            assert memories[1].commits == []  # Boot recovery does not replay committed deliveries.
            assert reopened.delivery_ledger.get(delivery_id)["state"] == "committed"
        finally:
            await reopened.close()
        assert_runtime_closed(reopened, memories[1])
        with pytest.raises(RuntimeError, match="closed"):
            reopened_store.read(ALICE, PERSONA)
        assert engine_tasks == ["chat", "chat_fast", "vision"] * 2 and len(planner_inputs) == 2
    asyncio.run(check())


def test_factory_closes_plugins_if_the_last_model_fails(tmp_path, monkeypatch):
    memories, _, _, _, build = isolate_factory(monkeypatch, tmp_path, social=True)
    create_engine = startup.EngineFactory.create

    def fail_vision(task):
        if task == "vision":
            raise RuntimeError("invalid vision configuration")
        return create_engine(task)

    monkeypatch.setattr(startup.EngineFactory, "create", fail_vision)
    closed = []
    close_plugin = PsychologyPlugin.close

    def capture_close(plugin):
        closed.append(plugin)
        close_plugin(plugin)

    monkeypatch.setattr(PsychologyPlugin, "close", capture_close)
    with pytest.raises(RuntimeError, match="invalid vision"):
        asyncio.run(build())
    assert memories[0].events == ["initialize", "close"]
    assert len(closed) == 1
    with pytest.raises(RuntimeError, match="closed"):
        closed[0].store.read(ALICE, PERSONA)
