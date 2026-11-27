"""A forgotten desktop episode cannot return through a relationship appraisal."""
import asyncio
import sqlite3
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from packages.plugins.memory.dialog_backend import DialogBackend
from packages.plugins.psychology import RoleStateStore
from packages.protocol.contracts.delivery import exchange_turn_id
from packages.protocol.contracts.identity import PlatformIdentity
from services.core.chatbot.character_life import CharacterLife
from services.core.chatbot.web_terms import TurnNeeds
from services.mind.runtime import MindRuntime
from tests.psychology.test_role_state_integration import PERSONA, make_runtime


OWNER = PlatformIdentity("desktop", "local")
SESSION = OWNER.key + ":session:default"


@pytest.mark.parametrize("social_enabled_at_deletion", [True, False])
def test_deleted_source_and_derived_relationship_leave_next_writer_request(tmp_path, social_enabled_at_deletion):
    async def run():
        memory = DialogBackend(tmp_path / "dialog")
        await memory.initialize()
        rt, planner, writer, roles, _ = make_runtime(tmp_path, memory=memory)
        mind = MindRuntime(tmp_path / "mind", mode="active")
        await mind.start(background=False)
        rt.character_life = CharacterLife(mind)
        rt.role_state_path = roles.path
        rt.web_term_engine = object()
        rt.turn_classifier = AsyncMock(return_value=TurnNeeds(terms=(), memory_scope="none", social_plan=True))
        secret = "この紫色の石は私だけの思い出なの。"
        try:
            async def send(text):
                pass

            assert await rt.process_message(identity=OWNER, conversation_key=SESSION, text=secret, send_text=send)
            source_id = memory.recent_sources(OWNER, SESSION)[0][0]
            assert roles.read(OWNER, PERSONA).last_user_text == secret
            # A later appraisal depends on the older exchange even though its
            # own delivered message and the planner's declared citation differ.
            planner.hint = "紫色の石について覚えていたい。"
            assert await rt.process_message(identity=OWNER, conversation_key=SESSION, text="別の話。", send_text=send)
            assert roles.read(OWNER, PERSONA).last_user_text == "別の話。"
            if not social_enabled_at_deletion:
                rt.coordinator.role_state_store = None
                rt.coordinator.social_reasoner = None
                roles.close()
            await rt.command_reply(OWNER, "/forget_episode " + source_id, conversation_key=SESSION)
            if not social_enabled_at_deletion:
                roles = RoleStateStore(rt.role_state_path)
                rt.coordinator.role_state_store = roles
                rt.coordinator.social_reasoner = planner
            assert roles.read(OWNER, PERSONA).to_prompt() is None
            assert memory.delivered_source_text(OWNER, SESSION, source_id) is None
            assert memory.recent_sources(OWNER, SESSION)[0][1] == "別の話。"
            rt.turn_classifier.return_value = TurnNeeds(terms=(), memory_scope="none", social_plan=False)
            assert await rt.process_message(identity=OWNER, conversation_key=SESSION, text="こんにちは。", send_text=send)
            assert secret not in str(writer.calls[-1]) and planner.hint not in writer.calls[-1]["system_prompt"]
        finally:
            await mind.close()
            await rt.close()
    asyncio.run(run())


def test_forgotten_pending_delivery_cannot_apply_relationship_during_recovery(tmp_path):
    async def run():
        memory = DialogBackend(tmp_path / "dialog")
        await memory.initialize()
        rt, _, _, roles, _ = make_runtime(tmp_path, memory=memory)
        mind = MindRuntime(tmp_path / "mind", mode="legacy")
        rt.character_life = CharacterLife(mind)
        ledger = rt.delivery_ledger
        try:
            delivery = uuid4().hex
            source = exchange_turn_id(delivery, "user")
            secret, reply = "消してほしいこと。", "わかったわ。"
            proposal = roles.propose(roles.read(OWNER, PERSONA), hint=secret, source_refs=["turn:" + source],
                                     user_text=secret, reply_text=reply)
            payload = ledger.payload(OWNER, SESSION, secret, reply, commit=True)
            payload.update(memory_user_text=secret, memory_store_identity=memory.storage_identity,
                           memory_backend="sennmem-dialog", memory_recorded_at=memory.recorded_at(),
                           role_state_user_text=secret, role_state_proposal=proposal)
            ledger.prepare(payload, [], delivery_id=delivery)
            ledger.transition(delivery, "prepared", "sending")
            ledger.transition(delivery, "sending", "delivered")
            await rt.command_reply(OWNER, "/forget_episode " + source, conversation_key=SESSION)
            await rt.retry_delivery_commits()
            assert ledger.get(delivery)["state"] == "committed"
            assert roles.read(OWNER, PERSONA).to_prompt() is None
            assert not rt.coordinator.sessions.get(SESSION)
        finally:
            await mind.close()
            await rt.close()
    asyncio.run(run())


def test_legacy_state_is_invalidated_and_stale_proposals_cannot_restore_it(tmp_path):
    path = tmp_path / "roles.sqlite"
    roles = RoleStateStore(path)
    def propose(text):
        return roles.propose(roles.read(OWNER, PERSONA), hint=text, source_refs=["turn:source"],
                             user_text=text, reply_text="yes")
    def commit(proposal, delivery):
        return roles.commit(proposal, identity=OWNER, user_text=proposal["user_text"], reply_text="yes",
                            delivery_id=delivery)

    delivery = uuid4().hex
    assert commit(propose("old"), delivery) == "applied"
    roles.close()
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE role_source")
        db.execute("DROP TABLE role_erasure")
    roles = RoleStateStore(path)
    try:
        pending = propose("old-dependent")
        roles.forget_source(OWNER, uuid4().hex, known_source=False)
        assert roles.read(OWNER, PERSONA).hint == "old"
        roles.forget_source(OWNER, exchange_turn_id(delivery, "user"), known_source=True)
        assert roles.read(OWNER, PERSONA).to_prompt() is None
        assert commit(pending, uuid4().hex) == "stale"
        assert commit(propose("new"), uuid4().hex) == "applied"
        roles.forget_source(OWNER, exchange_turn_id(delivery, "user"), known_source=False)
        assert roles.read(OWNER, PERSONA).hint == "new"
    finally:
        roles.close()


def test_withdrawal_before_upgrade_scrubs_legacy_role_before_first_writer_call(tmp_path):
    async def run():
        memory = DialogBackend(tmp_path / "dialog")
        await memory.initialize()
        rt, _, writer, roles, _ = make_runtime(tmp_path, memory=memory)
        secret = "以前已經要求刪除的內容。"
        delivery = uuid4().hex
        try:
            value = roles.propose(roles.read(OWNER, PERSONA), hint=secret, source_refs=["T1"],
                                  user_text=secret, reply_text="知道了。")
            roles.commit(value, identity=OWNER, user_text=secret, reply_text="知道了。", delivery_id=delivery)
            await memory.commit_delivered_exchange(OWNER, secret, "知道了。", delivery_id=delivery,
                                                  session_id=SESSION, recorded_at=memory.recorded_at())
            assert memory.forget_source(OWNER, SESSION, exchange_turn_id(delivery, "user"))
            roles.close()
            with sqlite3.connect(roles.path) as db:
                db.execute("DROP TABLE role_source")
                db.execute("DROP TABLE role_erasure")
            rt.coordinator.role_state_store = RoleStateStore(roles.path)
            await rt.coordinator.handle(identity=OWNER, text="你好。", conversation_key=SESSION,
                turn_needs=TurnNeeds(terms=(), memory_scope="none", social_plan=False), defer_commit=True)
            assert secret not in str(writer.calls[-1])
            assert rt.coordinator.role_state_store.read(OWNER, PERSONA).to_prompt() is None
        finally:
            await rt.close()
    asyncio.run(run())
