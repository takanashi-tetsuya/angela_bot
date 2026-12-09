import unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock
from packages.protocol.contracts.identity import PlatformIdentity
from packages.protocol.contracts.memory import MemoryRoute, RetrievedMemory
from services.core.chatbot.conversation import ConversationSessionBuffer
from services.core.chatbot.memory_receipt import (
    remember_delivery, previous_receipt, render_receipt, clear_receipt, inspection_context)
from packages.protocol.contracts.personal_owner import PersonalOwner, DESKTOP_SESSION


class MemoryReceiptTests(unittest.TestCase):
    def setUp(self):
        self.owner = PersonalOwner("123")
        self.identity = PlatformIdentity("telegram", "123")
        self.session = self.owner.telegram_session
        self.host = NS(sessions=ConversationSessionBuffer(personal_owner=self.owner),
                       memory_system=NS(backend_name="mem0", delivered_source_text=Mock(
                           side_effect=lambda identity, session, sid: {"old":"以前喜歡茶", "new":"不再喜歡茶"}.get(sid))))
        self.life = NS(allows=self.owner.allows)
        self.turn = NS(request=NS(identity=self.identity, session_key=self.session,
                                  character_life=self.life, public_group_context="", web=None,
                                  source_text="剛才依據哪些記憶？"),
                       plan=NS(route=MemoryRoute(True, False, False, "test")),
                       recorded_at="2026-12-09T12:00:00+09:00",
                       memory=RetrievedMemory("example", {"events":[{"id":"old"}],
                           "history":[{"source_id":"old","kind":"preference","effective_at_cutoff":False},
                                      {"source_id":"new","kind":"retract","effective_at_cutoff":False}]}))
        self.reply = NS(delivery_id="test", generation_metadata={"producer_stage":"writer_main",
            "native_tool_observations":[{"name":"recall_personal_memory","status":"empty","query":"do not expose"},
                                        {"name":"recall_personal_memory","status":"ok"}]})

    def test_receipt_reports_real_sources_not_causal_use(self):
        remember_delivery(self.host, self.turn, self.reply)
        receipt = previous_receipt(self.host, self.identity, self.session, self.life)
        self.assertEqual({row["source_id"] for row in receipt["records"]}, {"old", "new"})
        self.assertIn("not proof", receipt["note"])
        self.assertIn("不再喜歡茶", render_receipt(receipt))
        self.assertIn("old", inspection_context(self.host, self.turn))
        self.assertEqual(receipt["tool_observations"],
            [{"name":"recall_personal_memory","status":"empty"}, {"name":"recall_personal_memory","status":"ok"}])
        self.assertNotIn("do not expose", str(receipt))
        self.assertIn("recall_personal_memory", render_receipt(receipt))
        self.turn.request.source_text = "剛才使用了什麼工具？"
        self.assertIn("recall_personal_memory", inspection_context(self.host, self.turn))

    def test_shared_owner_not_other_account_or_group(self):
        remember_delivery(self.host, self.turn, self.reply)
        self.assertIsNotNone(previous_receipt(self.host, PlatformIdentity("desktop","local"), DESKTOP_SESSION,self.life))
        self.assertIsNone(previous_receipt(self.host, PlatformIdentity("telegram","456"),self.session,self.life))
        self.assertIsNone(previous_receipt(self.host,self.identity,"group",self.life))

    def test_forgotten_source_is_not_replayed(self):
        remember_delivery(self.host, self.turn, self.reply)
        self.host.memory_system.delivered_source_text.side_effect=lambda *_:None
        receipt=previous_receipt(self.host,self.identity,self.session,self.life)
        self.assertEqual(receipt["records"],[])
        clear_receipt(self.host,self.identity,self.session)
        self.assertIsNone(previous_receipt(self.host,self.identity,self.session,self.life))

    def test_no_sources_and_no_background_receipt(self):
        self.turn.memory=RetrievedMemory("",{},error="failure")
        remember_delivery(self.host,self.turn,self.reply)
        receipt=previous_receipt(self.host,self.identity,self.session,self.life)
        self.assertEqual(receipt["status"],"unavailable")
        self.assertEqual(receipt["records"],[])
        self.turn.request.public_group_context="group"
        self.reply.delivery_id="different"
        remember_delivery(self.host,self.turn,self.reply)
        self.assertEqual(previous_receipt(self.host,self.identity,self.session,self.life)["delivery_id"],"test")

    def test_clear_or_forget_invalidates_both_surfaces(self):
        remember_delivery(self.host,self.turn,self.reply)
        state = self.host.sessions.derived_context(self.identity,self.session)
        state.summary = object()
        desktop = PlatformIdentity("desktop","local")
        other = PlatformIdentity("telegram","456")
        self.assertIs(state,self.host.sessions.derived_context(desktop,DESKTOP_SESSION))
        self.assertIsNone(self.host.sessions.derived_context(other,self.session))
        self.host.sessions.clear(self.session, identity=other)
        self.assertIsNotNone(state.receipt)
        self.host.sessions.forget_exchange(DESKTOP_SESSION,"old",identity=desktop)
        self.assertIsNone(state.receipt)
        self.assertIsNone(state.summary)
        self.assertIsNone(previous_receipt(self.host,self.identity,self.session,self.life))
        remember_delivery(self.host,self.turn,self.reply)
        self.host.sessions.clear(DESKTOP_SESSION, identity=desktop)
        self.assertIsNone(previous_receipt(self.host,self.identity,self.session,self.life))

class OutboxMemoryReceiptTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_acknowledged_reply_publishes_bound_receipt(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import AsyncMock
        from services.core.chatbot.delivery import DeliveryLedger
        from services.core.chatbot.outbox import DeliveryOutbox
        from services.core.chatbot.memory_receipt import receipt_context, prepare_receipt
        from services.core.chatbot.reply import ChatReply

        owner = PersonalOwner("123")
        identity = PlatformIdentity("telegram", "123")
        session = owner.telegram_session
        life = NS(allows=owner.allows, mode="off")
        sessions = ConversationSessionBuffer(personal_owner=owner)
        memory = NS(backend_name="mem0", storage_identity="test",
                    delivered_source_text=lambda *_: "retrieved prior source",
                    source_was_forgotten=lambda *_: False)
        host = NS(sessions=sessions, memory_system=memory)
        req = NS(identity=identity, session_key=session, character_life=life,
                 public_group_context="", web=None)
        route = MemoryRoute(True, False, False, "test")
        retrieved = RetrievedMemory("context", {"events":[{"id":"prior"}]})
        turn = NS(request=req, plan=NS(route=route), memory=retrieved, recorded_at="2026-12-09T12:00:00+09:00")
        with tempfile.TemporaryDirectory() as tmp:
            ledger = DeliveryLedger(Path(tmp) / "delivery.db")
            try:
                box = DeliveryOutbox(ledger, host, None, memory, character_life=life)
                def prepare():
                    reply = ChatReply("answer", route, retrieved, generation_metadata={"producer_stage":"writer_main",
                                        "native_tool_observations":[{"name":"search_public_name","status":"ok"}]},
                                      memory_recorded_at=turn.recorded_at)
                    reply.pending_memory_receipt = prepare_receipt(host, turn, reply, receipt_context(host, req))
                    payload = DeliveryLedger.payload(identity, session, "question", reply.text, commit=True)
                    return box.prepare_reply(payload, reply, [], identity=identity,
                                             source_user_text="question", remember_user_text=True)
                failed = prepare()
                self.assertIsNone(previous_receipt(host, identity, session, life))
                with self.assertRaises(ConnectionError):
                    await box.deliver(failed, AsyncMock(side_effect=ConnectionError("uncertain")))
                self.assertIsNone(previous_receipt(host, identity, session, life))
                confirmed = prepare()
                await box.deliver(confirmed, AsyncMock())
                receipt = previous_receipt(host, identity, session, life)
                self.assertEqual(receipt["delivery_id"], confirmed["id"])
                self.assertEqual(receipt["records"][0]["source_excerpt"], "retrieved prior source")
                self.assertEqual(receipt["tool_observations"], [{"name":"search_public_name","status":"ok"}])
                self.assertNotIn("search_public_name", ledger.get(confirmed["id"])["payload"])
                self.assertNotIn("prior", ledger.get(confirmed["id"])["payload"])
                stale = prepare()
                async def clear_during_send(_):
                    sessions.clear(DESKTOP_SESSION, identity=PlatformIdentity("desktop", "local"))
                await box.deliver(stale, clear_during_send)
                self.assertIsNone(previous_receipt(host, identity, session, life))
            finally:
                ledger.close()
