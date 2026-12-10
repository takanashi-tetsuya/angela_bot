import tempfile
import unittest
from datetime import date
from pathlib import Path

from packages.plugins.memory.dialog_backend import DialogBackend
from packages.plugins.memory.mem0_backend import Mem0Backend
from packages.plugins.memory.src.sennmem.dialog_memory import DialogMemory, Event
from packages.protocol.contracts.identity import PlatformIdentity


class TemporalMemoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_scoped_timestamps_and_revision_context(self):
        with tempfile.TemporaryDirectory() as root:
            owner = PlatformIdentity("telegram", "123")
            backend = Mem0Backend(root)
            backend.initialize_source_ledger()
            # Deterministic retrieval of only the stale source, with actual source ledger.
            backend.candidate_sources = lambda scope, q, reports, raw: (
                reports, {r.source_id: 0.9 for r in reports if "我喜歡" in r.text})
            with backend._store(owner, "private") as store:
                for source, text, stamp in [
                    ("old", "我喜歡天文學", "2025-01-01T12:00:00+09:00"),
                    ("new", "我不再喜歡天文學", "2026-01-01T12:00:00+09:00")]:
                    event, claims = backend._encode(source_id=source, speaker="123", role="user",
                                                     recorded_at=stamp, text=text)
                    store.write(event, claims)
            backend.recorded_at = lambda: "2026-12-09T12:00:00+09:00"
            result = await backend.recall(owner, "天文學", session_id="private")
            event = result.raw_result["events"][0]
            self.assertIsNone(event["previous_recalled_at"])
            self.assertEqual(event["recalled_at"], "2026-12-09T03:00:00.000000+00:00")
            self.assertEqual(result.raw_result["temporal_reference"]["timezone"], "Asia/Tokyo")
            self.assertEqual([r["kind"] for r in result.raw_result["history"]], ["preference", "retract"])
            self.assertFalse(result.raw_result["history"][0]["effective_at_cutoff"])
            self.assertEqual(result.raw_result["history"][0]["next_report_at"],
                             result.raw_result["history"][1]["known_from"])
            with backend._store(owner, "private") as store:
                self.assertEqual(store.recall_times(["old"]), {})
            backend.recorded_at = lambda: "2026-12-09T12:01:00+09:00"
            result = await backend.recall(owner, "天文學", session_id="private")
            self.assertEqual(result.raw_result["events"][0]["previous_recalled_at"], event["recalled_at"])
            await backend.close()
            reopened = Mem0Backend(root)
            reopened.initialize_source_ledger()
            with reopened._store(owner, "private") as store:
                self.assertEqual(store.recall_times(["old"])["old"], "2026-12-09T03:01:00.000000+00:00")
                store.forget_source("old")
                store.flush_recall_times({"old": "2026-12-10T00:00:00+00:00"})
                self.assertEqual(store.recall_times(["old"]), {})
            with reopened._store(owner, "other") as store:
                self.assertEqual(store.recall_times(["old"]), {})
            await reopened.close()

    async def test_time_ranking_is_soft_and_historical_is_semantic(self):
        old = Event("old", "user", "123", "2025-01-01T12:00:00+09:00", "old")
        recent = Event("new", "user", "123", "2026-12-08T12:00:00+09:00", "new")
        scores = {"old": .81, "new": .80}
        options = {"reference_date": date(2026, 12, 9), "source_scores": scores}
        self.assertEqual(Mem0Backend._rank("現在", [old, recent], **options)[0].source_id, "new")
        self.assertEqual(Mem0Backend._rank("以前", [old, recent], **options)[0].source_id, "old")
        scores["old"] = .99
        self.assertEqual(Mem0Backend._rank("現在", [old, recent], **options)[0].source_id, "old")

    async def test_v5_migration_preserves_originals(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "dialog.sqlite"
            store = DialogMemory(path, "scope")
            identity = store.storage_identity
            store.write(Event("s", "user", "1", "2025-01-01T00:00:00+00:00", "sample"))
            store.close()
            with sqlite3.connect(path) as db:
                db.execute("DROP TABLE dialog_recall_access")
                db.execute("UPDATE dialog_metadata SET value='5' WHERE name='version'")
            store = DialogMemory(path, "scope")
            self.assertEqual(store.storage_identity, identity)
            self.assertEqual(store.events()[0].text, "sample")
            self.assertEqual(store.recall_times(["s"]), {})
            store.close()
