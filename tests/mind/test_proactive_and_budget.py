"""Phase 4 tests: persistent owner/self task lists, background budget & foreground preemption, and restrained proactive notes."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from services.autonomy.model import Settings
from services.mind.personal_agenda import local_entries
from services.mind.proactive_policy import (
    DeliveryContext,
    ProactiveCandidate,
    ProactiveNotebook,
    ProactiveRestraintPolicy,
    is_quiet_hours,
)
from services.mind.runtime import DEFAULT_MIN_INTERVAL_SECONDS, MindRuntime
from services.mind.scheduled_work import ScheduledWork, WorkResult


class TestTaskListAndBudgetDefaults(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="angela-p4-mind-")
        self.home = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_owner_and_self_todos_and_completion_in_scheduled_work(self) -> None:
        now = [1_700_000_000.0]
        work = ScheduledWork(self.home / "scheduled-work.sqlite", clock=lambda: now[0])

        owner_id = work.add("Track long-term refactor milestones", 3600, kind="research", origin="owner")
        self_id = work.add("Review yesterday's workspace test notes", 1800, kind="todo", origin="self")

        self.assertEqual(len(work.list(origin="owner")), 1)
        self.assertEqual(len(work.list(origin="self")), 1)

        entries = local_entries(work)
        by_id = {e.id: e for e in entries}
        self.assertEqual(by_id[f"local:{owner_id}"].origin, "owner")
        self.assertEqual(by_id[f"local:{owner_id}"].kind, "research")
        self.assertEqual(by_id[f"local:{self_id}"].origin, "self")
        self.assertEqual(by_id[f"local:{self_id}"].kind, "todo")

        # Completing a todo stops further due wakes.
        self.assertTrue(work.complete(self_id))
        self.assertFalse(work.complete(self_id))
        self.assertEqual(len(work.list(origin="self", status="done")), 1)
        due = work.due()
        self.assertIsNotNone(due)
        self.assertEqual(due["id"], owner_id)

    def test_budget_and_min_interval_defaults(self) -> None:
        cfg = Settings()
        self.assertEqual(cfg.daily_llm_budget, 60)
        self.assertEqual(Settings(daily_llm_budget=240).daily_llm_budget, 240)
        with self.assertRaises(ValueError):
            Settings(daily_llm_budget=241)

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ANGELA_MIND_MIN_INTERVAL", None)
            rt = MindRuntime(self.home)
            self.assertEqual(rt.min_interval, DEFAULT_MIN_INTERVAL_SECONDS)
            self.assertEqual(rt.min_interval, 300.0)

        with mock.patch.dict(os.environ, {"ANGELA_MIND_MIN_INTERVAL": "420"}):
            rt2 = MindRuntime(self.home)
            self.assertEqual(rt2.min_interval, 420.0)

    async def test_foreground_preempts_background_and_yields_idle_event(self) -> None:
        now = [1_700_000_000.0]
        started = asyncio.Event()

        async def _slow_provider(_req):
            started.set()
            await asyncio.sleep(30)
            return {"action": "quiet", "next_wake_seconds": 300}

        runtime = MindRuntime(
            self.home,
            mode="active",
            provider=_slow_provider,
            clock=lambda: now[0],
            min_interval=0.0,
        )
        await runtime.start(background=False)
        try:
            self.assertIsNotNone(runtime.proactive)
            self.assertFalse(runtime.foreground_active)
            self.assertTrue(runtime.wait_for_foreground_idle(0.1))

            bg_task = asyncio.create_task(runtime.step())
            await asyncio.wait_for(started.wait(), timeout=2.0)

            runtime.enter_foreground("fg-session")
            self.assertTrue(runtime.foreground_active)
            self.assertFalse(runtime.wait_for_foreground_idle(0.02))

            result = await asyncio.wait_for(bg_task, timeout=2.0)
            self.assertFalse(result)
            self.assertEqual(runtime.last_outcome, "interrupted")

            # Another thread waiting for foreground idle unblocks on leave_foreground.
            unblocked = threading.Event()

            def _waiter():
                if runtime.wait_for_foreground_idle(2.0):
                    unblocked.set()

            waiter = threading.Thread(target=_waiter, daemon=True)
            waiter.start()
            await asyncio.sleep(0.05)
            self.assertFalse(unblocked.is_set())

            runtime.leave_foreground("fg-session")
            waiter.join(timeout=2.0)
            self.assertTrue(unblocked.is_set())
            self.assertFalse(runtime.foreground_active)
        finally:
            await runtime.close()


class TestProactiveAssistanceRestraint(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="angela-p4-proactive-")
        self.db_path = Path(self._tmp.name) / "proactive-notes.sqlite"
        # 2026-12-09 13:00 Asia/Tokyo (waking hours)
        self.now = datetime(2026, 12, 9, 13, 0, tzinfo=ZoneInfo("Asia/Tokyo")).timestamp()
        self.notebook = ProactiveNotebook(self.db_path, clock=lambda: self.now)
        self.policy = ProactiveRestraintPolicy(
            min_settle_seconds=300.0,
            min_confidence=0.75,
            min_outreach_interval_seconds=3600.0,
            max_daily_outreach=2,
            dedup_window_seconds=24 * 3600.0,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _waking_ctx(self, **overrides) -> DeliveryContext:
        base = dict(
            enabled=True,
            silent=False,
            busy=False,
            foreground_active=False,
            quiet_enabled=True,
            quiet_start=1320,
            quiet_end=480,
            user_asked_for_space=False,
            blocked_topics=frozenset(),
        )
        base.update(overrides)
        return DeliveryContext(**base)

    def test_quiet_hours_wraparound(self) -> None:
        tz = ZoneInfo("Asia/Tokyo")
        late = datetime(2026, 12, 9, 23, 15, tzinfo=tz).timestamp()
        early = datetime(2026, 12, 10, 6, 30, tzinfo=tz).timestamp()
        noon = datetime(2026, 12, 9, 12, 0, tzinfo=tz).timestamp()
        self.assertTrue(is_quiet_hours(late, quiet_start=1320, quiet_end=480))
        self.assertTrue(is_quiet_hours(early, quiet_start=1320, quiet_end=480))
        self.assertFalse(is_quiet_hours(noon, quiet_start=1320, quiet_end=480))

    def test_private_note_first_settling_and_confidence_gating(self) -> None:
        # Low-confidence note stays private forever.
        low = self.notebook.stage_private_note(
            ProactiveCandidate(
                topic="minor_guess",
                note="Maybe the user wants a refactor later.",
                offer_text="必要ならリファクタリング手伝うよ。",
                trigger="context_shift",
                confidence=0.50,
            ),
            policy=self.policy,
        )
        self.assertEqual(low["status"], "staged")

        # High-confidence note stages privately first; cannot deliver immediately.
        cand = ProactiveCandidate(
            topic="backup_reminder",
            note="The user asked to double-check workspace snapshots before releasing.",
            offer_text="リリース前に作業ディレクトリの確認をしておこうか？",
            trigger="open_followup",
            confidence=0.88,
            urgency="normal",
        )
        first = self.notebook.stage_private_note(cand, policy=self.policy)
        reaffirmed = self.notebook.stage_private_note(cand, policy=self.policy)
        self.assertEqual(first["id"], reaffirmed["id"])
        self.assertEqual(reaffirmed["reaffirmed_count"], 2)

        # Immediately after staging -> blocked by settling period!
        claimed, reason = self.notebook.claim_for_delivery(self._waking_ctx(), policy=self.policy)
        self.assertIsNone(claimed)
        self.assertEqual(reason, "settling_in_private_note")

        # Advance past settle period -> foreground_active / busy / silent / quiet / space all block!
        self.now += 360.0
        for flag, expected_reason in (
            ({"enabled": False}, "disabled"),
            ({"silent": True}, "silent"),
            ({"busy": True}, "busy"),
            ({"foreground_active": True}, "foreground_active"),
            ({"user_asked_for_space": True}, "user_asked_for_space"),
            ({"blocked_topics": frozenset({"backup_reminder"})}, "below_confidence_threshold"),
        ):
            claimed, reason = self.notebook.claim_for_delivery(self._waking_ctx(**flag), policy=self.policy)
            self.assertIsNone(claimed)
            self.assertEqual(reason, expected_reason)

        # Quiet hours block delivery.
        saved_now = self.now
        self.now = datetime(2026, 12, 9, 23, 30, tzinfo=ZoneInfo("Asia/Tokyo")).timestamp()
        claimed, reason = self.notebook.claim_for_delivery(self._waking_ctx(), policy=self.policy)
        self.assertIsNone(claimed)
        self.assertEqual(reason, "quiet_hours")
        self.now = saved_now

        # Now waking, idle, settled -> reserves cleanly!
        claimed, reason = self.notebook.claim_for_delivery(self._waking_ctx(), policy=self.policy)
        self.assertEqual(reason, "reserved")
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], first["id"])
        self.assertEqual(claimed["status"], "reserved")

        self.assertTrue(self.notebook.finish_delivery(claimed["id"], "delivered"))

    def test_cooldown_topic_dedup_daily_cap_and_uncertain_no_retry(self) -> None:
        # Stage 3 distinct high-confidence candidates.
        for topic in ("topic_a", "topic_b", "topic_c"):
            self.notebook.stage_private_note(
                ProactiveCandidate(
                    topic=topic,
                    note=f"Private reflection about {topic}",
                    offer_text=f"{topic}について少し手伝おうか？",
                    trigger="due_task",
                    confidence=0.90,
                ),
                policy=self.policy,
            )

        self.now += 400.0
        c1, r1 = self.notebook.claim_for_delivery(self._waking_ctx(), policy=self.policy)
        self.assertEqual(r1, "reserved")
        self.notebook.finish_delivery(c1["id"], "delivered")

        # Immediately trying again hits cooldown.
        c_cool, r_cool = self.notebook.claim_for_delivery(self._waking_ctx(), policy=self.policy)
        self.assertIsNone(c_cool)
        self.assertEqual(r_cool, "cooldown")

        # Advance past 1-hour cooldown -> 2nd delivery allowed, mark uncertain (must never retry!).
        self.now += 3700.0
        c2, r2 = self.notebook.claim_for_delivery(self._waking_ctx(), policy=self.policy)
        self.assertEqual(r2, "reserved")
        self.assertNotEqual(c2["topic_key"], c1["topic_key"])
        self.notebook.finish_delivery(c2["id"], "uncertain")

        # Advance past cooldown again -> 3rd outreach same day hits daily_cap (max=2).
        self.now += 3700.0
        c3, r3 = self.notebook.claim_for_delivery(self._waking_ctx(), policy=self.policy)
        self.assertIsNone(c3)
        self.assertEqual(r3, "daily_cap")

        # Next local day (still within 24h dedup of topic_a): re-staging topic_a must be deduplicated.
        self.now = datetime(2026, 12, 10, 9, 0, tzinfo=ZoneInfo("Asia/Tokyo")).timestamp()
        # Suppress topic_c so only re-staged topic_a remains.
        for row in self.notebook.list_private_notes(status="staged"):
            self.notebook.suppress(row["id"])
        self.notebook.stage_private_note(
            ProactiveCandidate(
                topic=c1["topic"],
                note="Re-staging same topic within 24h",
                offer_text="同じ件、もう一度確認する？",
                trigger="due_task",
                confidence=0.92,
            ),
            policy=self.policy,
        )
        self.now += 400.0
        c_dup, r_dup = self.notebook.claim_for_delivery(self._waking_ctx(), policy=self.policy)
        self.assertIsNone(c_dup)
        self.assertEqual(r_dup, "topic_deduplicated")


if __name__ == "__main__":
    unittest.main()
