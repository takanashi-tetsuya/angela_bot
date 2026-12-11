"""Phase 5 verification: active temporal/association recall, RAM-first batch crash recovery, prompt layering, and surface audit."""
from __future__ import annotations

import os
import json
from pathlib import Path
import re
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from packages.protocol.contracts.delivery import exchange_turn_id
from packages.protocol.contracts.identity import PlatformIdentity
from packages.protocol.contracts.memory import RetrievedMemory
from packages.protocol.contracts.personal_owner import DESKTOP_SESSION, PersonalOwner
from services.core.chatbot.conversation import ConversationSessionBuffer
from services.core.chatbot.native_memory_tool import merge_observation, recall_personal
from services.core.chatbot.prompts.chat_prompts import CHAT_SYSTEM_TEMPLATE
from services.core.chatbot.native_memory_tool import MEMORY_RECALL_TOOL
from services.core.chatbot.web_answer import PUBLIC_SEARCH_TOOL
from services.core.chatbot.recent_context import DEFAULT_BATCH_SIZE, RecentContextStore
from services.core.sandbox_dialogue_bridge import SANDBOX_EXEC_TOOL
from services.core.surface_audit import audit_surfaces

_CJK_RE = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]")


class TestPhase5ActiveRecallTemporalAssociations(unittest.IsolatedAsyncioTestCase):
    async def test_recall_personal_preserves_temporal_revisions_and_associations(self) -> None:
        raw_result = {
            "events": [
                {
                    "id": "src-old",
                    "recorded_at": "2026-12-01T09:00:00+09:00",
                    "event_on": "2026-12-01",
                    "text": "I prefer tea.",
                },
                {
                    "id": "src-new",
                    "recorded_at": "2026-12-08T18:30:00+09:00",
                    "event_on": "2026-12-08",
                    "supersedes": "src-old",
                    "text": "Actually I switched to coffee.",
                },
            ],
            "history": [{"id": "hist-1", "support_ids": ["src-old", "src-new"]}],
            "clarifications": [{"id": "clar-1", "clarification_of": "src-old"}],
            "calendar_window": {"basis": "month", "start": "2026-12-01", "end": "2026-12-31"},
            "associations": [{"from": "src-old", "to": "src-new", "kind": "correction"}],
        }
        mem = RetrievedMemory("2026-12-08: switched to coffee (supersedes tea)", raw_result)
        host = SimpleNamespace(memory_system=SimpleNamespace(recall=AsyncMock(return_value=mem)))
        turn = SimpleNamespace(
            request=SimpleNamespace(
                identity=PlatformIdentity("desktop", "local"),
                session_key=DESKTOP_SESSION,
                allowed_scopes=None,
            )
        )

        payload, recalled = await recall_personal(host, turn, "drink preference changes")
        self.assertEqual(payload["status"], "ok")
        self.assertIn("switched to coffee", payload["evidence"])
        self.assertIs(recalled, mem)

        evidence = json.loads(payload["evidence"].split("\n", 1)[1])
        self.assertEqual(evidence["events"][0]["recorded_at"], "2026-12-01T09:00:00+09:00")
        self.assertEqual(evidence["events"][1]["event_on"], "2026-12-08")
        self.assertEqual(evidence["events"][1]["supersedes"], "src-old")
        self.assertEqual(evidence["history"][0]["support_ids"], ["src-old", "src-new"])
        self.assertEqual(evidence["clarifications"][0]["clarification_of"], "src-old")
        self.assertEqual(evidence["associations"][0]["kind"], "correction")
        self.assertNotIn("linked_sources", payload["evidence"])
        self.assertNotIn("temporal_context", payload)
        self.assertEqual(evidence["calendar_window"]["basis"], "month")

        merged = merge_observation(RetrievedMemory("", {}), mem)
        self.assertTrue(merged.raw_result["native_memory_recall"])
        self.assertEqual(len(merged.raw_result["associations"]), 1)
        self.assertEqual(len(merged.raw_result["events"]), 2)


class TestPhase5WorkingMemoryBatchCrashRecovery(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="angela-p5-wm-")
        self.path = Path(self._tmp.name) / "recent_context.sqlite"
        self.now = 1_700_000_000.0
        self.owner = PersonalOwner("42")
        self.desktop = PlatformIdentity("desktop", "local")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _append_n(self, store: RecentContextStore, start: int, count: int, *, step_seconds: float = 1.0) -> None:
        for i in range(start, start + count):
            self.now += step_seconds
            delivery = f"{i:032x}"
            store.append(
                "owner:42",
                exchange_turn_id(delivery, "user"),
                exchange_turn_id(delivery, "assistant"),
                f"user-{i}",
                f"user-{i}",
                f"persona-reply-{i}",
                delivered_at=self.now,
                max_messages=64,
            )

    def test_ram_first_batch_flush_and_unclean_crash_recovery(self) -> None:
        self.assertEqual(DEFAULT_BATCH_SIZE, 8)
        store = RecentContextStore(
            self.path,
            clock=lambda: self.now,
            batch_size=4,
            flush_interval_seconds=300.0,
        )

        # Turns 1..3 remain strictly in RAM (zero disk writes).
        with patch.object(store, "_disk", side_effect=AssertionError("unexpected disk write")):
            self._append_n(store, 1, 3)
        self.assertEqual(store.flush_count, 0)
        with sqlite3.connect(self.path) as disk:
            self.assertEqual(disk.execute("SELECT count(*) FROM recent_exchange").fetchone()[0], 0)

        # Turn 4 triggers batch flush #1 (4 exchanges committed atomically).
        self._append_n(store, 4, 1)
        self.assertEqual(store.flush_count, 1)

        # Turns 5..6 stay in RAM only.
        self._append_n(store, 5, 2)
        self.assertEqual(store.flush_count, 1)

        # Simulate unclean crash: DO NOT call store.close() or store.flush()!
        del store

        # Reopen after crash: recovers up to the latest committed batch (turns 1..4).
        recovered = RecentContextStore(self.path, clock=lambda: self.now, batch_size=4)
        rows, _ = recovered.read("owner:42", 64)
        self.assertEqual([r["user_text"] for r in rows], ["user-1", "user-2", "user-3", "user-4"])
        self.assertEqual(
            [r["reply_text"] for r in rows],
            ["persona-reply-1", "persona-reply-2", "persona-reply-3", "persona-reply-4"],
        )
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

        # Time-based batch flush triggers when flush_interval_seconds elapses even below batch_size.
        self._append_n(recovered, 7, 1, step_seconds=301.0)
        self.assertEqual(recovered.flush_count, 1)

        # Forget tombstone persists immediately and survives a subsequent crash.
        target_source = exchange_turn_id(f"{2:032x}", "user")
        recovered.forget("owner:42", target_source)
        del recovered

        after_forget = RecentContextStore(self.path, clock=lambda: self.now, batch_size=4)
        rows2, _ = after_forget.read("owner:42", 64)
        self.assertNotIn("user-2", [r["user_text"] for r in rows2])
        self.assertIn("user-7", [r["user_text"] for r in rows2])
        after_forget.close()


class TestPhase5PromptLayeringAndSurfaceAudit(unittest.TestCase):
    def test_system_and_tool_prompts_are_concise_english_and_separate_from_working_memory(self) -> None:
        for label, prompt in (
            ("CHAT_SYSTEM_TEMPLATE", CHAT_SYSTEM_TEMPLATE),
            ("memory_recall", MEMORY_RECALL_TOOL.prompt_guidance),
            ("public_search", PUBLIC_SEARCH_TOOL.prompt_guidance),
            ("sandbox", SANDBOX_EXEC_TOOL.prompt_guidance),
        ):
            with self.subTest(label=label):
                self.assertTrue(prompt.strip())
                self.assertIsNone(_CJK_RE.search(prompt), f"{label} should stay concise English")

        # Confirm working memory stores only delivered persona exchanges, never system prompts.
        with tempfile.TemporaryDirectory(prefix="angela-p5-layer-") as tmp:
            store = RecentContextStore(Path(tmp) / "ctx.sqlite", batch_size=1)
            buf = ConversationSessionBuffer(20, recent_store=store, personal_owner=PersonalOwner("42"))
            delivery = "f" * 32
            buf.add_delivered_exchange(
                PlatformIdentity("desktop", "local"),
                DESKTOP_SESSION,
                "おはよう、アンジェラ",
                "おはよう！今日もよろしくね。",
                source_user_text="おはよう、アンジェラ",
                user_id=exchange_turn_id(delivery, "user"),
                reply_id=exchange_turn_id(delivery, "assistant"),
                delivered_at=1_700_000_000.0,
            )
            turns = buf.get(DESKTOP_SESSION)
            self.assertEqual([t.role for t in turns], ["user", "assistant"])
            self.assertEqual(turns[1].content, "おはよう！今日もよろしくね。")
            buf.close()

    def test_surface_audit_reports_live_integration_status_honestly(self) -> None:
        report = audit_surfaces()
        self.assertEqual(
            set(report.keys()),
            {"godot_desktop", "telegram", "qwen3_tts", "psychology", "motion", "sandbox_helper"},
        )
        self.assertTrue(report["godot_desktop"]["ready"])
        self.assertTrue(report["telegram"]["ready"])
        self.assertTrue(report["qwen3_tts"]["ready"])
        self.assertTrue(report["psychology"]["ready"])
        self.assertTrue(report["motion"]["ready"])
        self.assertTrue(report["sandbox_helper"]["ready"])


if __name__ == "__main__":
    unittest.main()
