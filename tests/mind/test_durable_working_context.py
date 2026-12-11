"""Confirmed working context survives restart and stays scoped to the owner's surfaces."""
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest

from packages.protocol.contracts.identity import PlatformIdentity
from packages.protocol.contracts.personal_owner import PersonalOwner, DESKTOP_SESSION
from packages.protocol.contracts.delivery import exchange_turn_id
from services.core.chatbot.conversation import ConversationSessionBuffer
from services.core.chatbot.recent_context import RecentContextStore

OWNER = PersonalOwner("42")
TELEGRAM = PlatformIdentity("telegram", "42")
DESKTOP = PlatformIdentity("desktop", "local")
OTHER = PlatformIdentity("telegram", "43")


class DurableWorkingContext(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "context.sqlite"
        self.now = 1000

    def open(self, size=20, owner=OWNER):
        return ConversationSessionBuffer(size, recent_store=RecentContextStore(self.path, clock=lambda: self.now),
                                         personal_owner=owner)

    def add(self, buffer, delivery, text, *, identity=DESKTOP, session=DESKTOP_SESSION, at=None):
        buffer.add_delivered_exchange(identity, session, text, "答え：" + text,
            source_user_text="original:" + text, user_id=exchange_turn_id(delivery, "user"),
            reply_id=exchange_turn_id(delivery, "assistant"), delivered_at=self.now if at is None else at)

    def test_history_times_migrate_legacy_rows_and_keep_original_user_report_time(self):
        import sqlite3
        scope = OWNER.telegram_session
        with sqlite3.connect(self.path) as db:
            db.execute("""CREATE TABLE recent_exchange (
                scope TEXT NOT NULL, source_id TEXT NOT NULL, reply_id TEXT NOT NULL,
                user_text TEXT NOT NULL, source_user_text TEXT, reply_text TEXT NOT NULL,
                delivered_at REAL NOT NULL, PRIMARY KEY(scope, source_id))""")
            db.execute("INSERT INTO recent_exchange VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (scope, "legacy-user", "legacy-reply", "old", "old", "reply", 1000))
        b = self.open()
        self.assertEqual([m.history_timestamp for m in b.get(DESKTOP_SESSION)],
                         ["1970-01-01T00:16:40+00:00"] * 2)
        b.add_delivered_exchange(DESKTOP, DESKTOP_SESSION, "new", "reply",
            user_id="new-user", reply_id="new-reply",
            user_recorded_at="1970-01-01T09:33:20+09:00", delivered_at=2005)
        b.close()
        b = self.open()
        user, assistant = b.get(DESKTOP_SESSION)[-2:]
        self.assertEqual(user.history_timestamp, "1970-01-01T00:33:20+00:00")
        self.assertEqual(assistant.history_timestamp, "1970-01-01T00:33:25+00:00")
        self.assertEqual(user.content, "new")
        b.close()

    def test_ordinary_turns_do_not_access_disk_until_shutdown(self):
        from unittest.mock import patch
        import sqlite3
        b = self.open()
        with patch.object(b.recent_store, "_disk", side_effect=AssertionError("disk I/O during turn")):
            self.add(b, "a"*32, "first")
            self.add(b, "b"*32, "second")
            self.assertEqual(len(b.get(DESKTOP_SESSION)), 4)
        with sqlite3.connect(self.path) as disk:
            self.assertEqual(disk.execute("SELECT count(*) FROM recent_exchange").fetchone()[0], 0)
        b.close()
        b.close()
        self.assertEqual(len(self.open().get(DESKTOP_SESSION)), 4)

    def test_shutdown_merges_independent_scopes_and_respects_clear(self):
        first = self.open(owner=None)
        second = self.open(owner=None)
        self.add(first, "a"*32, "desktop")
        self.add(second, "b"*32, "telegram", identity=TELEGRAM, session=OWNER.telegram_session)
        first.close()
        second.close()
        restored = self.open(owner=None)
        self.assertEqual(len(restored.get(DESKTOP_SESSION)), 2)
        self.assertEqual(len(restored.get(OWNER.telegram_session)), 2)
        self.now += 1
        stale = self.open(owner=None)
        self.add(stale, "c"*32, "stale", identity=TELEGRAM, session=OWNER.telegram_session)
        self.now += 1
        restored.clear(OWNER.telegram_session, identity=TELEGRAM)
        stale.close()
        restored.close()
        self.assertFalse(self.open(owner=None).get(OWNER.telegram_session))

    def test_database_rejects_links_and_shared_parent(self):
        import os
        original = self.path.with_name("original")
        original.write_text("untouched")
        self.path.symlink_to(original)
        with self.assertRaises((OSError, PermissionError)):
            self.open()
        self.path.unlink()
        os.link(original, self.path)
        with self.assertRaises(PermissionError):
            self.open()
        self.path.unlink()
        self.assertEqual(original.read_text(), "untouched")
        self.path.parent.chmod(0o777)
        try:
            with self.assertRaises(PermissionError):
                self.open()
        finally:
            self.path.parent.chmod(0o700)

    def test_verified_owner_and_restart(self):
        first, second = "a"*32, "b"*32
        b = self.open()
        self.add(b, first, "数学を勉強している")
        self.now += 1
        self.add(b, second, "整数論", identity=TELEGRAM, session=OWNER.telegram_session)
        b.close()
        restored = self.open()
        turns = restored.get_for(TELEGRAM, OWNER.telegram_session)
        self.assertEqual([t.content for t in turns],
                         ["数学を勉強している", "答え：数学を勉強している", "整数論", "答え：整数論"])
        self.assertEqual(restored.get_for(DESKTOP, DESKTOP_SESSION), turns)
        self.assertEqual(turns[-2].source_user_text, "original:整数論")
        self.assertEqual(turns[-1].reply_to, turns[-2].message_id)
        self.assertFalse(restored.get_for(OTHER, OWNER.telegram_session))
        self.assertFalse(restored.get_for(TELEGRAM, "telegram:42:1:42"))
        self.assertFalse(self.open(owner=PersonalOwner("43")).get_for(DESKTOP, DESKTOP_SESSION))
        with self.assertRaises(PermissionError):
            self.add(restored, "c"*32, "spoofed", identity=OTHER, session=OWNER.telegram_session)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_private_telegram_restart_without_character_life_owner_binding(self):
        b = self.open(owner=None)
        self.add(b, "a"*32, "previous private turn", identity=TELEGRAM,
                 session=OWNER.telegram_session)
        self.add(b, "b"*32, "desktop separately")
        self.add(b, "c"*32, "group conversation", identity=OTHER,
                 session="telegram:-100:root:group:-100:root:43")
        b.close()
        restored = self.open(owner=None)
        self.assertEqual([t.content for t in restored.get_for(TELEGRAM, OWNER.telegram_session)],
                         ["previous private turn", "答え：previous private turn"])
        self.assertEqual([t.content for t in restored.get_for(DESKTOP, DESKTOP_SESSION)],
                         ["desktop separately", "答え：desktop separately"])
        self.assertFalse(restored.get_for(OTHER, OWNER.telegram_session))
        self.assertFalse(restored.get_for(OTHER, "telegram:-100:root:group:-100:root:43"))
        self.assertEqual(restored.clear(OWNER.telegram_session, identity=OTHER), 0)
        self.assertEqual(restored.clear(OWNER.telegram_session, identity=TELEGRAM), 2)
        self.assertFalse(self.open(owner=None).get_for(TELEGRAM, OWNER.telegram_session))

    def test_unconfirmed_and_other_session_not_persisted(self):
        b = self.open()
        b.add(DESKTOP_SESSION, "assistant", "ephemeral speech")
        self.add(b, "a"*32, "other", identity=OTHER, session="telegram:43:root:43")
        self.assertEqual(len(b.get("telegram:43:root:43")), 2)
        self.assertFalse(self.open().get(DESKTOP_SESSION))
        self.assertFalse(self.open().get("telegram:43:root:43"))

    def test_window_and_replay_never_restore_evicted_text(self):
        b = self.open(4)
        for i in range(3):
            self.now += 1
            self.add(b, f"{i+1:032x}", str(i))
        b.close()
        restored = self.open(4)
        self.assertEqual([t.content for t in restored.get(DESKTOP_SESSION)], ["1", "答え：1", "2", "答え：2"])
        self.add(restored, f"{1:032x}", "0", at=1001)
        self.assertEqual([t.content for t in restored.get(DESKTOP_SESSION)], ["1", "答え：1", "2", "答え：2"])

    def test_clear_survives_restart_and_delayed_confirmed_replay(self):
        b = self.open()
        self.add(b, "a"*32, "old")
        self.now += 1
        self.assertEqual(b.clear(OWNER.telegram_session, identity=OTHER), 0)
        self.assertEqual(b.clear(OWNER.telegram_session, identity=TELEGRAM), 2)
        b.close()
        restored = self.open()
        self.add(restored, "a"*32, "old", at=1000)
        self.add(restored, "b"*32, "pending old delivery", at=1000.5)
        self.assertFalse(restored.get(DESKTOP_SESSION))
        self.now += 1
        self.add(restored, "c"*32, "new")
        self.assertEqual(len(restored.get(DESKTOP_SESSION)), 2)

    def test_forget_pair_and_future_pending_replay(self):
        b = self.open()
        self.add(b, "a"*32, "forget me")
        self.now += 1
        self.add(b, "b"*32, "keep me")
        b.forget_exchange(OWNER.telegram_session, exchange_turn_id("b"*32, "user"), identity=OTHER)
        b.forget_exchange(OWNER.telegram_session, exchange_turn_id("b"*32, "user"))
        for delivery in ("a"*32, "c"*32):
            b.forget_exchange(OWNER.telegram_session, exchange_turn_id(delivery, "user"), identity=TELEGRAM)
        b.close()
        restored = self.open()
        self.add(restored, "a"*32, "forget me")
        self.add(restored, "c"*32, "pending forgotten exchange")
        self.assertEqual([t.content for t in restored.get(DESKTOP_SESSION)], ["keep me", "答え：keep me"])


class DeliveryEntryPointTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_enables_context_without_character_life(self):
        from unittest.mock import AsyncMock, Mock, patch
        from services.core.chatbot import startup
        from services.core.chatbot.runtime import AdapterRuntime
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            memory = Mock(backend_name="sennmem", supports_documents=False)
            memory.initialize = AsyncMock()
            memory.close = AsyncMock()
            async def launch():
                with patch.object(startup, "PROJECT_ROOT", root), patch.dict("os.environ", {
                    "CONVERSATION_INBOX_DIR": "data/inbox",
                    "USER_MODEL_SETTINGS_PATH": "data/settings.json",
                    "ADAPTER_EVENT_DB_PATH": "data/events.db",
                    "ADAPTER_DELIVERY_DB_PATH": "data/delivery.db",
                }):
                    return await startup.create_runtime(AdapterRuntime, memory_factory=lambda _: memory,
                        psychology_factory=lambda *_: None, engine_factory=lambda _: Mock(), character_life=None)
            first = await launch()
            try:
                first.coordinator.sessions.add_delivered_exchange(TELEGRAM, OWNER.telegram_session,
                    "前の会話", "覚えているわ", user_id="startup-user", reply_id="startup-reply")
            finally:
                await first.close()
            second = await launch()
            try:
                self.assertEqual([t.content for t in second.coordinator.sessions.get_for(TELEGRAM, OWNER.telegram_session)],
                                 ["前の会話", "覚えているわ"])
            finally:
                await second.close()

    async def test_outbox_persists_only_acknowledged_turns(self):
        from services.core.chatbot.delivery import DeliveryLedger
        from services.core.chatbot.outbox import DeliveryOutbox
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def sessions():
                return ConversationSessionBuffer(recent_store=RecentContextStore(root / "context.sqlite"),
                                                 personal_owner=OWNER)

            ledger = DeliveryLedger(root / "outbox.sqlite")
            b = sessions()
            outbox = DeliveryOutbox(ledger, SimpleNamespace(sessions=b), None,
                                    SimpleNamespace(backend_name="sennmem"))
            async def send_ok(text):
                self.assertIn(text, ("answer", "notice"))
            async def send_uncertain(text):
                raise ConnectionError("no acknowledgement")
            try:
                good = ledger.prepare(DeliveryLedger.payload(DESKTOP, DESKTOP_SESSION, "delivered", "answer", commit=True), [])
                self.assertTrue(await outbox.deliver(good, send_ok))
                bad = ledger.prepare(DeliveryLedger.payload(TELEGRAM, OWNER.telegram_session, "uncertain", "answer", commit=True), [])
                with self.assertRaises(ConnectionError):
                    await outbox.deliver(bad, send_uncertain)
                notice = ledger.prepare(DeliveryLedger.payload(DESKTOP, DESKTOP_SESSION, "/status", "notice", commit=False), [])
                self.assertTrue(await outbox.deliver(notice, send_ok))
                b.close()
                self.assertEqual([t.content for t in sessions().get_for(TELEGRAM, OWNER.telegram_session)],
                                 ["delivered", "answer"])
            finally:
                ledger.close()

    async def test_confirmed_context_survives_crash_without_ram_flush(self):
        from services.core.chatbot.delivery import DeliveryLedger
        from services.core.chatbot.outbox import DeliveryOutbox
        from unittest.mock import AsyncMock
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def sessions(owner=OWNER):
                return ConversationSessionBuffer(recent_store=RecentContextStore(root / "context.sqlite"),
                                                 personal_owner=owner)
            ledger = DeliveryLedger(root / "outbox.sqlite")
            first = sessions()
            memory = SimpleNamespace(backend_name="sennmem")
            outbox = DeliveryOutbox(ledger, SimpleNamespace(sessions=first), None, memory)
            send = AsyncMock()
            try:
                # A legacy committed row was never explicitly opted into recovery.
                legacy = ledger.prepare(DeliveryLedger.payload(DESKTOP, DESKTOP_SESSION, "legacy", "answer", commit=True), [])
                ledger.transition(legacy["id"], "prepared", "sending")
                ledger.transition(legacy["id"], "sending", "delivered")
                ledger.transition(legacy["id"], "delivered", "committed")
                keep_payload = DeliveryLedger.payload(DESKTOP, DESKTOP_SESSION, "keep", "answer", commit=True)
                keep_payload["memory_recorded_at"] = "2026-12-10T21:15:00+09:00"
                keep = ledger.prepare(keep_payload, [])
                stamped = outbox.prepare_reply(
                    DeliveryLedger.payload(DESKTOP, DESKTOP_SESSION, "new", "reply", commit=True),
                    SimpleNamespace(user_recorded_at="2026-12-10T12:16:00+00:00"), [],
                    identity=DESKTOP, source_user_text="new", remember_user_text=True,
                )
                forget = ledger.prepare(DeliveryLedger.payload(TELEGRAM, OWNER.telegram_session, "forget", "answer", commit=True), [])
                await outbox.deliver(keep, send)
                await outbox.deliver(stamped, send)
                await outbox.deliver(forget, send)
                first.forget_exchange(OWNER.telegram_session, exchange_turn_id(forget["id"], "user"), identity=TELEGRAM)
                # Raw status never enters working memory.
                notice = ledger.prepare(DeliveryLedger.payload(DESKTOP, DESKTOP_SESSION, "status", "notice", commit=False), [])
                await outbox.deliver(notice, send)
                # Simulate process loss without the ordinary shutdown flush.
                first.recent_store._ram.close()
                restored = sessions()
                replay = DeliveryOutbox(ledger, SimpleNamespace(sessions=restored), None, memory)
                replay.restore_recent_context()
                replay.restore_recent_context()
                history = restored.get_for(TELEGRAM, OWNER.telegram_session)
                self.assertEqual([t.content for t in history], ["keep", "answer", "new", "reply"])
                self.assertEqual([t.history_timestamp for t in history if t.role == "user"],
                                 ["2026-12-10T12:15:00+00:00", "2026-12-10T12:16:00+00:00"])
                self.assertEqual(send.await_count, 4)
                self.assertIsNone(ledger.get(legacy["id"])["context_scope"])
                self.assertIsNone(ledger.get(notice["id"])["context_scope"])
                restored.clear(DESKTOP_SESSION, identity=DESKTOP)
                replay.restore_recent_context()
                self.assertFalse(restored.get_for(TELEGRAM, OWNER.telegram_session))
                restored.close()
                other = sessions(PersonalOwner("43"))
                DeliveryOutbox(ledger, SimpleNamespace(sessions=other), None, memory).restore_recent_context()
                self.assertFalse(other.get_for(DESKTOP, DESKTOP_SESSION))
                other.close()
            finally:
                ledger.close()

    async def test_reopened_context_reaches_actual_writer(self):
        from unittest.mock import AsyncMock, Mock, patch
        from services.core.chatbot.chat_service import ConversationCoordinator
        from services.core.chatbot.llm.engine import GenerationText
        from services.core.chatbot.web_terms import TurnNeeds
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "context.sqlite"
            b = ConversationSessionBuffer(recent_store=RecentContextStore(path), personal_owner=OWNER)
            delivery = "a"*32
            b.add_delivered_exchange(DESKTOP, DESKTOP_SESSION, "整数論を勉強しています", "いいわね",
                user_id=exchange_turn_id(delivery, "user"), reply_id=exchange_turn_id(delivery, "assistant"))
            b.close()
            restored = ConversationSessionBuffer(recent_store=RecentContextStore(path), personal_owner=OWNER)
            memory = Mock()
            memory.recorded_at.return_value = None
            recorded = []
            def respond(**kwargs):
                recorded.append([(m.role, m.content) for m in kwargs["messages"]])
                return GenerationText("続きを聞かせてね。", finish_reason="stop")
            engine = SimpleNamespace(generate_response=AsyncMock(side_effect=respond))
            coordinator = ConversationCoordinator(chat_engine=engine, memory_system=memory,
                system_prompt_factory=lambda _: "system", sessions=restored)
            from services.core.personal_session_state import PersonalSessionState
            session_state = PersonalSessionState()
            sender = AsyncMock()
            with session_state.admission(allowed=True, send=sender) as (send, settle):
                with patch("services.core.chatbot.retrieval.time", return_value=1000):
                    reply = await coordinator.handle(identity=TELEGRAM, conversation_key=OWNER.telegram_session,
                        text="さっきの続き", defer_commit=True,
                        turn_needs=TurnNeeds(terms=(), memory_scope="none", social_plan=False))
                self.assertEqual([event.phase for event in session_state.snapshot()[0]],
                    ["admitted", "recalled", "prepared", "generated", "reviewed", "reply_ready"])
                await send(reply.text)
                settle(True)
            events, active = session_state.snapshot()
            self.assertEqual(active, 0)
            self.assertEqual([event.phase for event in events][-2:], ["transport_ack", "handled"])
            self.assertEqual(len({event.turn_id for event in events}), 1)
            self.assertEqual(reply.user_recorded_at, "1970-01-01T00:16:40+00:00")
            history = restored.get(DESKTOP_SESSION)
            self.assertEqual(recorded[-1], [
                *[(m.role, m.as_history_message().content) for m in history],
                recorded[-1][-2],
                ("user", "[Message recorded at: 1970-01-01T00:16:40+00:00]\nさっきの続き")])
            self.assertTrue(recorded[-1][-2][1].startswith("TURN CONTEXT"))
            self.assertEqual(len(restored.get(DESKTOP_SESSION)), 2)
