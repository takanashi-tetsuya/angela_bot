"""New deployments have identity configuration, not inherited experiences."""
import asyncio
from pathlib import Path
import sqlite3
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from packages.plugins.memory.dialog_backend import DialogBackend
from packages.protocol.contracts.identity import PlatformIdentity
from services.core.plugin_manager import load_memory
from services.mind.store import MindStore


ROOT = Path(__file__).resolve().parents[2]


class InitialMemoryTests(unittest.TestCase):
    def test_initial_profile_contains_only_identity_and_style(self):
        path = ROOT / "services/core/chatbot/prompts/angela_initial.toml"
        raw = path.read_text()
        profile = tomllib.loads(raw)
        self.assertEqual(set(profile), {"persona", "desktop_attention"})
        self.assertEqual(profile["persona"]["reply_language"], "ja")
        self.assertIn("アンジェラ・バルザック", profile["persona"]["name"])
        self.assertIn("ディーヴァ", raw)
        self.assertIn("ディンゴ", raw)
        self.assertIn("フロンティアセッター", raw)
        self.assertFalse(profile.get("episode"))
        self.assertFalse(profile.get("concept"))
        self.assertNotIn("A local AI companion", raw)
        self.assertNotIn("Frontier Setter", raw)
        self.assertNotIn("丁戈", raw)

    def test_legacy_background_uses_japanese_terms(self):
        profile = tomllib.loads((ROOT / "services/core/chatbot/prompts/angela_2014.toml").read_text())
        self.assertEqual(profile["persona"]["name"], "アンジェラ・バルザック")
        self.assertEqual(len(profile["episode"]), 6)
        self.assertEqual(len(profile["concept"]), 4)
        self.assertEqual(len(profile["connection"]), 4)
        self.assertEqual(profile["episode"][1]["terms"][1], "フロンティアセッター")
        self.assertEqual(profile["episode"][2]["terms"][0], "マテリアルボディ")

    def test_new_memory_and_existing_ledger_are_not_seeded(self):
        async def scenario(root):
            who = PlatformIdentity("telegram", "42")
            session = who.key + ":session:default"
            with patch.dict("os.environ", {"AEVNEMA_DIALOG_DIR": str(root / "dialog")}):
                memory = load_memory(root)
                await memory.initialize()
                try:
                    self.assertFalse(memory.supports_documents)
                    self.assertEqual(memory.authorize_knowledge_bases(who, None), ())
                    self.assertFalse(memory.recent_sources(who, session))
                    self.assertFalse((await memory.recall(who, "以前の任務", session_id=session)).context)
                finally:
                    await memory.close()
                # Write a real attributed source using the pre-existing ledger path.
                previous = DialogBackend(root / "dialog")
                previous.initialize_source_ledger()
                storage_id = previous.storage_identity
                await previous.commit_delivered_exchange(
                    who, "青いノートを月光と呼んでいる。", "わかったわ。",
                    delivery_id="3" * 32, session_id=session, recorded_at="2026-12-06T00:00:00+00:00")
                await previous.close()
                restored = load_memory(root)
                await restored.initialize()
                try:
                    self.assertEqual(restored.storage_identity, storage_id)
                    self.assertTrue(any("月光" in text for _, text in restored.recent_sources(who, session)))
                    self.assertEqual(restored.authorize_knowledge_bases(who, None), ())
                finally:
                    await restored.close()

        with tempfile.TemporaryDirectory() as tmp:
            asyncio.run(scenario(Path(tmp)))

    def test_superseded_profile_is_not_exposed_but_history_is_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mind.sqlite"
            store = MindStore(path, clock=lambda: 100.0)
            old = store.append_event("character.profile", "old", "identity.profile", "old film background")
            user = store.append_event("desktop.dialogue", "u1", "dialogue.delivered", "real interaction")
            new = store.append_event("character.profile", "new", "identity.profile", "local AI companion")
            snapshot = store.snapshot()
            visible = {event.id for event in snapshot.events}
            self.assertIn(new, visible)
            self.assertIn(user, visible)
            self.assertNotIn(old, visible)
            self.assertNotIn(old, snapshot.pending_events)
            # Restart and re-register the same profile without duplication or data loss.
            reopened = MindStore(path, clock=lambda: 200.0)
            self.assertEqual(reopened.append_event("character.profile", "new", "identity.profile",
                                                  "local AI companion"), new)
            self.assertNotIn(old, {event.id for event in reopened.snapshot().events})
            with sqlite3.connect(path) as db:
                self.assertEqual(db.execute("SELECT text,reviewed,revoked FROM events WHERE id=?", (old,)).fetchone(),
                                 ("old film background", 1, 0))


if __name__ == "__main__":
    unittest.main()
