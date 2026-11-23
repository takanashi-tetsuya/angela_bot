"""Real role-state SQLite and delivery lifecycle; only model outputs are fake."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from services.core.chatbot.chat_service import ConversationCoordinator
from services.core.chatbot.delivery import DeliveryLedger
from services.core.chatbot.event_dedup import EventClaim, PersistentEventDeduplicator
from packages.plugins.psychology import RoleStateStore
from services.core.chatbot.reply_notices import is_known_failure_notice
from services.core.chatbot.runtime import AdapterRuntime
from packages.plugins.psychology import PlanPayload, SocialPlan
from packages.plugins.psychology.sources import build_packet
from services.core.chatbot.llm.user_settings import UserModelSettingsStore
from packages.protocol.contracts.memory import RetrievedMemory
from services.core.chatbot.conversation import ConversationJournal, ConversationSessionBuffer
from packages.protocol.contracts.identity import PlatformIdentity

PERSONA = "Actor A; kind but independent."
HINT = "PRIVATE_ROLE_STATE_SENTINEL:角色感到安心，願意耐心陪伴。"
ALICE = PlatformIdentity("test", "alice")


class Memory:
    backend_name = "sennmem"
    storage_identity = "memory-store-test"
    def __init__(self):
        self.commits, self.fail = [], False
    async def recall(self, *args, **kwargs):
        return RetrievedMemory("", {"backend": self.backend_name, "memories": []})
    async def commit_delivered_exchange(self, identity, user, reply, **kwargs):
        if self.fail:
            raise RuntimeError("simulated memory failure")
        self.commits.append((identity.key, user, reply, kwargs))
    async def close(self):
        pass


class Planner:
    def __init__(self):
        self.calls, self.hint = [], HINT
    async def plan(self, **kwargs):
        self.calls.append(kwargs)
        payload = PlanPayload(hint="", relationship_update=self.hint, refs=["T1"] if self.hint else [])
        return SocialPlan("ready", payload, source_map={"T1": "turn:source"})


class Writer:
    def __init__(self):
        self.calls = []
    async def generate_response(self, **kwargs):
        self.calls.append(kwargs)
        return "Delivered reply."


def make_runtime(path, *, ledger=True, memory=None, persona=PERSONA):
    memory = memory or Memory()
    planner, writer = Planner(), Writer()
    store = RoleStateStore(path / "role_state.sqlite", is_failure_notice=is_known_failure_notice)
    journal = ConversationJournal(path / "journal", batch_exchanges=1)
    coordinator = ConversationCoordinator(chat_engine=writer, memory_system=memory,
        system_prompt_factory=lambda context: "Writer persona " + persona + context,
        persona_prompt_factory=lambda: persona, sessions=ConversationSessionBuffer(),
        journal=journal, social_reasoner=planner, role_state_store=store)
    runtime = AdapterRuntime(memory=memory, journal=journal, ingestion_worker=None,
        growth_worker=None, model_settings_store=UserModelSettingsStore(path / "settings.json"),
        coordinator=coordinator, vision_engine=writer, semaphore=asyncio.Semaphore(2),
        event_deduplicator=PersistentEventDeduplicator(path / "events.sqlite"),
        delivery_ledger=DeliveryLedger(path / "delivery.sqlite") if ledger else None)
    return runtime, planner, writer, store, memory


def test_updating_speaking_voice_preserves_existing_relationship(tmp_path):
    async def check():
        runtime, planner, _, store, _ = make_runtime(tmp_path, ledger=False)
        try:
            first = await runtime.coordinator.handle(identity=ALICE, text="Hello", defer_commit=True)
            await first.finalize()
            assert store.read(ALICE, PERSONA).revision == 1

            new_voice = PERSONA + " Talks like an old friend."
            runtime.coordinator.speaking_persona_factory = lambda: new_voice
            await runtime.coordinator.handle(identity=ALICE, text="You're back!", defer_commit=True)
            assert planner.calls[-1]["persona"] == new_voice
            assert planner.calls[-1]["previous_role_state"]["hint"] == HINT
            assert store.read(ALICE, new_voice).revision == 0
        finally:
            await runtime.close()
    asyncio.run(check())


@pytest.mark.parametrize("ledger", [False, True])
def test_state_is_delivery_bound_private_and_cross_session_persistent(tmp_path, ledger):
    async def check():
        runtime, planner, writer, store, memory = make_runtime(tmp_path, ledger=ledger)
        sent = []
        async def send(text):
            assert store.read(ALICE, PERSONA).revision == 0
            sent.append(text)
        try:
            reply = await runtime.coordinator.handle(identity=ALICE, text="Hello", conversation_key="room-a", defer_commit=True)
            assert store.read(ALICE, PERSONA).revision == 0
            assert HINT not in json.dumps(reply.generation_metadata, ensure_ascii=False)
            assert HINT not in repr(reply)
            # Discarding a prepared reply has no state effect.
            assert await runtime.process_message(identity=ALICE, text="Hello", conversation_key="room-a", send_text=send)
            assert sent == ["Delivered reply."]
            assert store.read(ALICE, PERSONA).revision == 1
            await runtime.command_reply(ALICE, "/clear", conversation_key="room-a")
            assert runtime.coordinator.sessions.get("room-a") == []
            assert store.read(ALICE, PERSONA).revision == 1
            assert HINT not in str(memory.commits)
            assert all(HINT not in p.read_text() for p in (tmp_path / "journal").rglob("*.txt"))
        finally:
            await runtime.close()
        runtime2, planner2, _, store2, _ = make_runtime(tmp_path, ledger=ledger)
        try:
            assert store2.read(ALICE, PERSONA).revision == 1
            assert store2.read(PlatformIdentity("test", "bob"), PERSONA).revision == 0
            assert store2.read(ALICE, "Different persona").revision == 0
            await runtime2.coordinator.handle(identity=ALICE, text="A new room", conversation_key="room-b", defer_commit=True)
            previous = planner2.calls[-1]["previous_role_state"]
            assert previous["hint"] == HINT
            assert previous["last_real_exchange"] == {"user": "Hello", "assistant": "Delivered reply."}
            assert store2.read(ALICE, PERSONA).revision == 1
        finally:
            await runtime2.close()
    asyncio.run(check())


@pytest.mark.parametrize("ledger", [False, True])
@pytest.mark.parametrize("planner_mode", ["empty", "invalid", "raises"])
def test_restarted_new_session_writer_keeps_prior_state_when_planner_has_no_new_guidance(
        tmp_path, ledger, planner_mode):
    async def check():
        runtime, _, _, _, _ = make_runtime(tmp_path, ledger=ledger)
        async def send(text): pass
        try:
            assert await runtime.process_message(identity=ALICE, text="Earlier interaction", conversation_key="old-room", send_text=send)
        finally:
            await runtime.close()
        restarted, _, writer, store, memory = make_runtime(tmp_path, ledger=ledger)
        calls, replies = [], []
        class NoNewGuidance:
            async def plan(self, **kwargs):
                calls.append(kwargs)
                if planner_mode == "raises":
                    raise ValueError("planner unavailable")
                if planner_mode == "invalid":
                    return SocialPlan("invalid_or_unavailable", failure_reason="invalid_schema")
                return SocialPlan("ready", PlanPayload(hint="", refs=[]))
        restarted.coordinator.social_reasoner = NoNewGuidance()
        handle = restarted.coordinator.handle
        async def capture_reply(**kwargs):
            reply = await handle(**kwargs)
            replies.append(reply)
            return reply
        restarted.coordinator.handle = capture_reply
        try:
            assert restarted.coordinator.sessions.get("new-room") == []
            assert await restarted.process_message(identity=ALICE,
                text="OOC: please answer plainly this time.", conversation_key="new-room", send_text=send)
            assert len(calls) == len(writer.calls) == len(replies) == 1
            assert calls[0]["previous_role_state"]["hint"] == HINT
            prompt = writer.calls[0]["system_prompt"]
            assert HINT in prompt and "先前已提交的角色主觀狀態" in prompt
            assert "可能過時或有誤" in prompt and "出戲（OOC）要求、更正及界線優先" in prompt
            assert store.read(ALICE, PERSONA).revision == 1
            reply = replies[0]
            assert reply.role_state_proposal is None
            metadata = reply.generation_metadata["social_reasoning"]
            assert metadata["status"] == {"empty": "ready", "invalid": "invalid_or_unavailable", "raises": "unavailable"}[planner_mode]
            assert not metadata.get("has_guidance", False)
            assert HINT not in json.dumps(reply.generation_metadata, ensure_ascii=False)
            assert HINT not in str(memory.commits)
            assert all(HINT not in path.read_text() for path in (tmp_path / "journal").rglob("*.txt"))
        finally:
            await restarted.close()
    asyncio.run(check())


def test_current_role_guidance_follows_prior_state_and_both_are_scrubbed(tmp_path):
    async def check():
        runtime, planner, writer, store, _ = make_runtime(tmp_path, ledger=False)
        try:
            first = await runtime.coordinator.handle(identity=ALICE, text="First", defer_commit=True)
            await first.finalize()
            planner.hint = "CURRENT_ROLE_STATE_SENTINEL:角色改為保持距離。"
            second = await runtime.coordinator.handle(identity=ALICE, text="Correction", conversation_key="new-room", defer_commit=True)
            prompt = writer.calls[-1]["system_prompt"]
            assert prompt.index(HINT) < prompt.index(planner.hint)
            metadata = json.dumps(second.generation_metadata, ensure_ascii=False)
            assert HINT not in metadata and planner.hint not in metadata
            assert second.generation_metadata["social_reasoning"]["has_guidance"] is True
            assert store.read(ALICE, PERSONA).revision == 1
        finally:
            await runtime.close()
    asyncio.run(check())


def test_transient_reaction_then_correction_across_delivered_exchanges(tmp_path):
    from packages.plugins.psychology import SocialReasoner

    boundary = "After being interrupted, ask to present my own work."
    revision = "The interruption was requested. I trust them to help when asked."
    responses = [
        ("Embarrassed in front of the group.", boundary),
        ("Less upset today; continue calmly.", ""),
        ("Listen without reliving the old incident.", boundary),
        ("Relieved after learning who requested the interruption.", revision),
    ]

    class Appraisals:
        progress_streaming = True

        async def generate_response(self, **options):
            packet = json.loads(options["messages"][0].content)
            current = [s for s in packet["sources"] if s["role"] == "user"][-1]
            hint, update = responses.pop(0)
            return json.dumps({"hint": hint, "relationship_update": update, "refs": [current["id"]]})

    async def check():
        runtime, _, writer, store, memory = make_runtime(tmp_path, ledger=False)
        runtime.coordinator.social_reasoner = SocialReasoner(Appraisals())
        try:
            for message, expected in [
                ("I answered the audience's question for you.", 1),
                ("Good morning.", 1),
                ("I was talking about that same presentation.", 1),
                ("You had asked me to field that question.", 2),
            ]:
                async def send(_):
                    pass
                assert await runtime.process_message(identity=ALICE, text=message,
                    conversation_key=message, send_text=send)
                saved = store.read(ALICE, PERSONA)
                assert saved.revision == expected
                assert saved.hint == (revision if expected == 2 else boundary)
            assert "Less upset today" in writer.calls[1]["system_prompt"]
            assert "Less upset today" not in writer.calls[2]["system_prompt"]
            assert "Relieved after" not in store.read(ALICE, PERSONA).hint
            assert boundary not in str(memory.commits)
        finally:
            await runtime.close()
    asyncio.run(check())


def test_delivered_state_survives_memory_failure_and_restart_without_resend(tmp_path):
    async def check():
        runtime, _, writer, store, memory = make_runtime(tmp_path)
        memory.fail = True
        claim = EventClaim("test", "account", "one")
        sent = []
        async def send(text): sent.append(text)
        assert await runtime.process_message(identity=ALICE, text="Hello", conversation_key="room",
            send_text=send, event_claims=[claim])
        row = runtime.delivery_ledger.find([claim])
        assert row["state"] == "delivered" and store.read(ALICE, PERSONA).revision == 1
        payload = json.loads(row["payload"])
        assert "role_state_proposal" in payload and payload["role_state_user_text"] == "Hello"
        await runtime.retry_delivery_commits()
        assert store.read(ALICE, PERSONA).revision == 1
        await runtime.close()
        restarted, _, writer2, store2, memory2 = make_runtime(tmp_path)
        try:
            await restarted.retry_delivery_commits()
            assert restarted.delivery_ledger.find([claim])["state"] == "committed"
            assert store2.read(ALICE, PERSONA).revision == 1
            assert await restarted.process_message(identity=ALICE, text="Hello", conversation_key="room",
                send_text=send, event_claims=[claim])
            assert sent == ["Delivered reply."] and writer2.calls == []
            assert len(memory2.commits) == 1 and HINT not in str(memory2.commits)
        finally:
            await restarted.close()
    asyncio.run(check())


@pytest.mark.parametrize("ledger", [False, True])
@pytest.mark.parametrize("cancel", [False, True])
def test_failed_or_cancelled_send_never_updates_role_state(tmp_path, ledger, cancel):
    async def check():
        runtime, _, _, store, memory = make_runtime(tmp_path, ledger=ledger)
        async def fail(text):
            if cancel:
                raise asyncio.CancelledError()
            raise ConnectionError("send failed")
        try:
            operation = runtime.process_message(identity=ALICE, text="Hello", conversation_key="room", send_text=fail)
            if cancel:
                with pytest.raises(asyncio.CancelledError): await operation
            else:
                assert await operation is False
            assert store.read(ALICE, PERSONA).revision == 0 and memory.commits == []
            if ledger:
                row = runtime.delivery_ledger.db.execute("SELECT * FROM delivery").fetchone()
                assert row["state"] == "delivery_uncertain"
                with pytest.raises(ValueError, match="confirmed delivery"):
                    await runtime.outbox.commit(row)
                assert runtime.delivery_ledger.pending_commits() == []
        finally:
            await runtime.close()
    asyncio.run(check())


def test_out_of_order_finalizers_and_mutated_proposals_cannot_overwrite_new_state(tmp_path):
    async def check():
        runtime, planner, _, store, _ = make_runtime(tmp_path, ledger=False)
        try:
            first = await runtime.coordinator.handle(identity=ALICE, text="First", conversation_key="a", defer_commit=True)
            planner.hint = "NEWER_ROLE_REACTION"
            second = await runtime.coordinator.handle(identity=ALICE, text="Second", conversation_key="b", defer_commit=True)
            await second.finalize()
            await first.finalize()
            await second.finalize()
            current = store.read(ALICE, PERSONA)
            assert current.revision == 1 and current.hint == "NEWER_ROLE_REACTION"
            assert current.last_user_text == "Second"
            planner.hint = "A new stance from the third exchange."
            third = await runtime.coordinator.handle(identity=ALICE, text="Third", defer_commit=True)
            third.role_state_proposal["tampered"] = True
            with pytest.raises(ValueError, match="proposal changed"):
                await third.finalize()
            assert store.read(ALICE, PERSONA).revision == 1
        finally:
            await runtime.close()
    asyncio.run(check())


@pytest.mark.parametrize("user_text", ["Look", ""])
@pytest.mark.parametrize("ledger", [False, True])
def test_state_keeps_human_input_not_generated_vision_caption(tmp_path, user_text, ledger):
    async def check():
        memory = Memory()
        runtime, planner, writer, store, _ = make_runtime(tmp_path, memory=memory, ledger=ledger)
        class Vision:
            async def generate_response(self, *args, **kwargs): return "GENERATED_IMAGE_DESCRIPTION"
        runtime.vision_engine = Vision()
        async def send(text): pass
        try:
            assert await runtime.process_message(identity=ALICE, text=user_text, conversation_key="room", send_text=send,
                images=[(b"synthetic image", "image/png")])
            current = store.read(ALICE, PERSONA)
            assert current.revision == 1 and current.last_user_text == user_text
            planned_user = planner.calls[-1]["messages"][-1]
            assert planned_user.source_user_text == user_text
            assert "GENERATED_IMAGE_DESCRIPTION" in planned_user.content
            sent_user = runtime.coordinator.sessions.get("room")[0]
            assert sent_user.source_user_text == user_text
            assert "GENERATED_IMAGE_DESCRIPTION" in sent_user.content
            assert "GENERATED_IMAGE_DESCRIPTION" in writer.calls[-1]["messages"][-1].content
            for turns in (planner.calls[-1]["messages"], [sent_user]):
                packet, refs, _ = build_packet(turns, planner.calls[-1]["memory"])
                human = [source for source in packet["sources"] if source["role"] == "user"]
                generated = [source for source in packet["sources"] if source["role"] == "model_generated_context"]
                assert len(human) == len(generated) == 1
                assert human[0]["content"] == user_text
                assert "GENERATED_IMAGE_DESCRIPTION" not in human[0]["content"]
                assert "GENERATED_IMAGE_DESCRIPTION" in generated[0]["content"]
                assert human[0]["id"] != generated[0]["id"]
                assert human[0]["id"].startswith("T") and generated[0]["id"].startswith("T")
                assert refs[human[0]["id"]] != refs[generated[0]["id"]]
            if ledger:
                row = runtime.delivery_ledger.db.execute("SELECT * FROM delivery").fetchone()
                payload = json.loads(row["payload"])
                assert payload["role_state_user_text"] == user_text
                assert row["state"] == "committed"
        finally:
            await runtime.close()
    asyncio.run(check())


def test_empty_or_noncontract_plans_do_not_create_state(tmp_path):
    async def check():
        runtime, planner, _, store, _ = make_runtime(tmp_path, ledger=False)
        try:
            planner.hint = ""
            reply = await runtime.coordinator.handle(identity=ALICE, text="Hello", defer_commit=True)
            assert reply.role_state_proposal is None
            await reply.finalize()
            class Custom:
                async def plan(self, *, messages, memory, persona):
                    return SimpleNamespace(prompt_addendum=lambda: "Custom guide", metadata=lambda: {"status": "ready"})
            runtime.coordinator.social_reasoner = Custom()
            reply = await runtime.coordinator.handle(identity=ALICE, text="Next", defer_commit=True)
            assert reply.role_state_proposal is None
            await reply.finalize()
            assert store.read(ALICE, PERSONA).revision == 0
        finally:
            await runtime.close()
    asyncio.run(check())


@pytest.mark.parametrize("user_text", ["Look", ""])
def test_vision_source_survives_pending_delivery_restart_without_role_proposal(
        tmp_path, monkeypatch, user_text):
    async def check():
        import services.core.chatbot.outbox as outbox_module
        memory = Memory()
        runtime, planner, _, store, _ = make_runtime(tmp_path, memory=memory)
        planner.hint = ""
        class Vision:
            async def generate_response(self, *args, **kwargs): return "GENERATED_IMAGE_DESCRIPTION"
        runtime.vision_engine = Vision()
        sent = []
        async def send(text): sent.append(text)
        def fail_journal(*args, **kwargs): raise OSError("simulated temporary journal failure")
        try:
            with monkeypatch.context() as patch:
                patch.setattr(outbox_module, "write_exchange", fail_journal)
                assert await runtime.process_message(identity=ALICE, text=user_text,
                    conversation_key="room", send_text=send, images=[(b"synthetic image", "image/png")])
            row = runtime.delivery_ledger.db.execute("SELECT * FROM delivery").fetchone()
            payload = json.loads(row["payload"])
            assert row["state"] == "delivered" and "role_state_proposal" not in payload
            assert payload["source_user_text"] == user_text
            assert runtime.coordinator.sessions.get("room")[0].source_user_text == user_text
            assert store.read(ALICE, PERSONA).revision == 0
        finally:
            await runtime.close()
        restarted_memory = Memory()
        restarted, _, writer, store2, _ = make_runtime(tmp_path, memory=restarted_memory)
        try:
            await restarted.retry_delivery_commits()
            row = restarted.delivery_ledger.db.execute("SELECT * FROM delivery").fetchone()
            assert row["state"] == "committed" and sent == ["Delivered reply."]
            assert writer.calls == [] and store2.read(ALICE, PERSONA).revision == 0
            recovered_user = restarted.coordinator.sessions.get("room")[0]
            assert recovered_user.source_user_text == user_text
            packet, _, _ = build_packet([recovered_user], RetrievedMemory("", {"memories": []}))
            assert [s["content"] for s in packet["sources"] if s["role"] == "user"] == [user_text]
            generated = [s["content"] for s in packet["sources"] if s["role"] == "model_generated_context"]
            assert len(generated) == 1 and "GENERATED_IMAGE_DESCRIPTION" in generated[0]
        finally:
            await restarted.close()
    asyncio.run(check())


def test_console_role_state_path_defaults_to_console_directory_and_respects_env(tmp_path, monkeypatch):
    import os
    from unittest.mock import patch
    from services.core.chatbot import console as chat_console
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    options = chat_console.parser().parse_args(["--data-dir", str(tmp_path / "console")])
    with patch.dict(os.environ):
        os.environ.pop("AEVNEMA_ROLE_STATE_PATH", None)
        chat_console.configure_environment(options)
        assert os.environ["AEVNEMA_ROLE_STATE_PATH"] == str(tmp_path / "console/role_state.sqlite")
        os.environ["AEVNEMA_ROLE_STATE_PATH"] = str(tmp_path / "explicit.sqlite")
        chat_console.configure_environment(options)
        assert os.environ["AEVNEMA_ROLE_STATE_PATH"] == str(tmp_path / "explicit.sqlite")
