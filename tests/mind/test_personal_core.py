import asyncio
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from datetime import datetime
from zoneinfo import ZoneInfo

from packages.protocol.contracts.identity import PlatformIdentity
from packages.protocol.contracts.personal_owner import PersonalOwner, DESKTOP_SESSION
from packages.protocol.contracts.delivery import exchange_turn_id
from packages.plugins.memory.dialog_backend import DialogBackend
from services.core.chatbot.conversation import ConversationSessionBuffer
from services.core.chatbot.telegram_life import SharedPersonalLife
from services.mind.runtime import MindRuntime
from services.mind.model import ThoughtDraft, NoteDraft


class PersonalCoreTests(unittest.TestCase):
    def test_memory_uses_existing_owner_scope_and_withdrawal(self):
        async def run(root):
            owner = PersonalOwner("42")
            telegram = PlatformIdentity("telegram", "42")
            desktop = PlatformIdentity("desktop", "local")
            stranger = PlatformIdentity("telegram", "43")
            group = PlatformIdentity("telegram", "group:42:root:42")
            store = DialogBackend(root)
            store.initialize_source_ledger()
            delivery = "a" * 32
            source = exchange_turn_id(delivery, "user")
            await store.commit_delivered_exchange(
                telegram, "青いノートが好き。", "そうね。", delivery_id=delivery,
                session_id=owner.telegram_session, recorded_at="2026-12-07T12:00:00+09:00")
            # Existing owner's history becomes readable from the exact local surface.
            store.personal_owner = owner
            self.assertEqual(store.delivered_source_text(desktop, DESKTOP_SESSION, source), "青いノートが好き。")
            self.assertIsNone(store.delivered_source_text(stranger, "telegram:43:root:43", source))
            self.assertIsNone(store.delivered_source_text(group, "telegram:42:root:group:42:root:42", source))
            self.assertIsNone(store.delivered_source_text(desktop, "other-session", source))
            other = "b" * 32
            await store.commit_delivered_exchange(
                desktop, "数学を勉強している。", "面白そうね。", delivery_id=other,
                session_id=DESKTOP_SESSION, recorded_at="2026-12-07T12:01:00+09:00")
            self.assertEqual(store.delivered_source_text(telegram, owner.telegram_session,
                                                        exchange_turn_id(other, "user")), "数学を勉強している。")
            self.assertTrue(store.forget_source(telegram, owner.telegram_session, source))
            self.assertIsNone(store.delivered_source_text(desktop, DESKTOP_SESSION, source))
            self.assertTrue(store.source_was_forgotten(desktop, DESKTOP_SESSION, source))
            await store.close()
        with tempfile.TemporaryDirectory() as temp:
            asyncio.run(run(Path(temp)))

    def test_working_memory_is_same_buffer_only_for_owner(self):
        owner = PersonalOwner("42")
        sessions = ConversationSessionBuffer()
        sessions.personal_owner = owner
        sessions.add(DESKTOP_SESSION, "user", "数学の話")
        self.assertEqual(sessions.get(owner.telegram_session)[0].content, "数学の話")
        self.assertFalse(sessions.get("telegram:43:root:43"))
        self.assertFalse(sessions.get("telegram:42:1:42"))
        sessions.add(owner.telegram_session, "assistant", "聞かせて。")
        self.assertEqual(len(sessions.get(DESKTOP_SESSION)), 2)
        self.assertEqual(sessions.clear(owner.telegram_session), 0)
        self.assertEqual(sessions.clear(owner.telegram_session, identity=PlatformIdentity('telegram','42')), 2)
        self.assertFalse(sessions.get(DESKTOP_SESSION))

    def test_one_mind_and_remote_note_restricted_to_text_sources(self):
        async def run(root):
            now = datetime(2026,12,7,12,tzinfo=ZoneInfo("Asia/Tokyo")).timestamp()
            mind = MindRuntime(root, clock=lambda: now)
            with patch("services.mind.runtime.role_background", return_value=("sample","アンジェラ")):
                await mind.start(background=False)
            try:
                owner = PersonalOwner("42")
                life = SharedPersonalLife(mind, owner)
                self.assertIs(life.runtime, mind)
                self.assertTrue(life.allows(PlatformIdentity("desktop","local"), DESKTOP_SESSION))
                self.assertTrue(life.allows(PlatformIdentity("telegram","42"), owner.telegram_session))
                self.assertFalse(life.contact_enabled())
                life.command(["on"])
                self.assertTrue(life.contact_enabled())
                event = mind.store.append_event("desktop.dialogue","source","dialogue.delivered","星座が好きよ。", audience="local")
                snapshot = mind.store.snapshot()
                self.assertTrue(mind.store.commit(snapshot, ThoughtDraft(note=NoteDraft(
                    text="星について考えたい。",utterance="好きな星座は？", links=[event]))))
                note = mind.store.speech_note()
                self.assertTrue(life.allows_outbound_note(note))
                mind.store.append_event("desktop.activity","local-screen","screen.corroborated","private screen", audience="local")
                snapshot = mind.store.snapshot()
                self.assertTrue(mind.store.commit(snapshot, ThoughtDraft(note=NoteDraft(
                    text="新しい話題を考えたい。",utterance="ねえ、話をしよう。",links=[event]))))
                self.assertFalse(life.allows_outbound_note(mind.store.speech_note()))
                life.command(["off"])
                self.assertFalse(life.contact_enabled())
            finally:
                await mind.close()
        with tempfile.TemporaryDirectory() as temp:
            asyncio.run(run(Path(temp)))

    def test_messaging_uses_existing_runtime_and_releases_lock(self):
        from apps.desktop.platform_session import unified_bot_session
        async def run(root):
            from types import SimpleNamespace
            runtime = object()
            agent = SimpleNamespace(messaging_runtime=AsyncMock(return_value=runtime))
            started = asyncio.Event()
            async def adapter(*, shared_runtime):
                self.assertIs(shared_runtime, runtime)
                started.set()
                await asyncio.Event().wait()
            path = root / "bot.lock"
            with patch("services.core.chatbot.__main__.bot_lock_path", return_value=path), \
                 patch("services.core.chatbot.__main__.run_adapters", side_effect=adapter):
                async with unified_bot_session(agent) as task:
                    await asyncio.wait_for(started.wait(), 2)
                    self.assertTrue(path.exists())
                    self.assertFalse(task.done())
                self.assertTrue(task.cancelled())
                self.assertFalse(path.exists())
            agent.messaging_runtime.assert_awaited_once()
        with tempfile.TemporaryDirectory() as temp:
            asyncio.run(run(Path(temp)))
