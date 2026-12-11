"""End-to-end tests verifying all foreground <-> background MindRuntime pipeline links."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from packages.protocol.contracts.delivery import exchange_turn_id
from packages.protocol.contracts.identity import PlatformIdentity
from packages.protocol.contracts.personal_owner import PersonalOwner
from services.core.chatbot.conversation import ConversationSessionBuffer
from services.core.chatbot.memory_notes import MemoryNotes
from services.core.chatbot.recent_context import RecentContextStore
from services.core.chatbot.telegram_life import SharedPersonalLife, TelegramCharacterLife
from services.mind.deliberation import build_context
from services.mind.model import NoteDraft, SandboxCommandDraft, ScheduledTaskDraft, ThoughtDraft
from services.mind.runtime import MindRuntime
from services.mind.scheduled_work import WorkResult
from services.mind.store import MindStore


@dataclass(frozen=True)
class _Room:
    bot_id: int
    user_id: int
    thread_id: int = 0


class _FakeMemory:
    storage_identity = "store-1"

    def __init__(self, texts: dict[str, str]):
        self._texts = texts

    def delivered_source_text(self, identity, session, source_id):
        return self._texts.get(source_id)


class PipelineWiringTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="angela-pipeline-")
        self.home = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_revisit_close_with_closing_note_does_not_loop(self) -> None:
        now = [10_000.0]
        store = MindStore(self.home / "mind.sqlite", owner="desktop:local", clock=lambda: now[0])
        ev = store.append_event("desktop.dialogue", "u1", "dialogue.delivered", "面接が近いよ。", audience="local")
        snap1 = store.snapshot()
        self.assertTrue(
            store.commit(
                snap1,
                ThoughtDraft(
                    note=NoteDraft(text="面接の話題を覚えておく。", kind="hypothesis", links=[ev]),
                    revisit_after=600.0,
                ),
            )
        )
        # Advance past revisit_at -> note becomes due revisit.
        now[0] += 700.0
        snap2 = store.snapshot()
        self.assertIsNotNone(snap2.revisit)
        self.assertFalse(snap2.pending_events)
        # Model closes revisit AND still writes a closing reflection note.
        self.assertTrue(
            store.commit(
                snap2,
                ThoughtDraft(
                    note=NoteDraft(text="s1のrevisitをクローズする。", kind="hypothesis", links=[snap2.revisit]),
                    revisit_action="close",
                    revisit_after=600.0,
                ),
            )
        )
        # Advance another 700s -> must NOT trigger a self-feeding revisit on the closing note!
        now[0] += 700.0
        snap3 = store.snapshot()
        self.assertIsNone(snap3.revisit)

    def test_remote_text_allowed_permits_sandbox_gateway_and_blocks_screen_activity(self) -> None:
        now = [10_000.0]
        store = MindStore(self.home / "mind.sqlite", owner="desktop:local", clock=lambda: now[0])
        sbx_ev = store.append_event(
            "sandbox.gateway",
            "exec-1",
            "sandbox.result",
            "command=ls status=ok exit_code=0\nnotes.txt",
            audience="shareable",
        )
        snap = store.snapshot()
        self.assertTrue(
            store.commit(
                snap,
                ThoughtDraft(
                    note=NoteDraft(
                        text="ワークスペースを確認したわ。",
                        utterance="ファイルを確認しておいたよ。",
                        links=[sbx_ev],
                        audience="shareable",
                    ),
                    revisit_after=600.0,
                ),
            )
        )
        note_id = store.snapshot().focus
        self.assertIsNotNone(note_id)
        self.assertTrue(store.remote_text_allowed(note_id))

        # Screen observations must remain blocked for remote surfaces.
        screen_ev = store.append_event("desktop.activity", "scr-1", "screen.corroborated", "editor", audience="local")
        snap2 = store.snapshot()
        self.assertTrue(
            store.commit(
                snap2,
                ThoughtDraft(
                    note=NoteDraft(text="画面を見た。", utterance="画面見たよ。", links=[screen_ev]),
                    revisit_after=600.0,
                ),
            )
        )
        self.assertFalse(store.remote_text_allowed(store.snapshot().focus))

    async def test_project_records_both_user_and_assistant_reply_and_revokes_both(self) -> None:
        now = [datetime(2026, 12, 10, 12, 0, tzinfo=ZoneInfo("Asia/Tokyo")).timestamp()]
        mind = MindRuntime(self.home, owner="desktop:local", clock=lambda: now[0], min_interval=0.0)
        with patch("services.mind.runtime.role_background", return_value=("rev1", "アンジェラ")):
            await mind.start(background=False)
        try:
            owner = PersonalOwner("42")
            life = SharedPersonalLife(mind, owner)
            identity = PlatformIdentity("telegram", "42")
            delivery_id = "11111111-1111-1111-1111-111111111111"
            user_source = exchange_turn_id(delivery_id, "user")
            long_user = "ユーザー発話：" + ("あ" * 350)
            long_reply = "アンジェラ返答：ごめん、英語が混ざったわ。" + ("い" * 350)
            mem = _FakeMemory({user_source: long_user})

            with patch.dict(os.environ, {"ANGELA_TELEGRAM_MIND_USER_ID": "42"}):
                life.project(mem, identity, owner.telegram_session, delivery_id, "store-1", reply_text=long_reply)

            snap = mind.store.snapshot()
            ctx = build_context(snap, now[0], {})
            by_type = {row["evidence_type"]: row for row in ctx.request["sources"]}
            self.assertIn("user_report", by_type)
            self.assertIn("angela_reply", by_type)
            self.assertEqual(by_type["angela_reply"]["speaker"], "angela")
            # Excerpt raised beyond old 220-char truncation.
            self.assertGreater(len(by_type["user_report"]["text"]), 300)
            self.assertGreater(len(by_type["angela_reply"]["text"]), 300)

            # Forgetting user_source revokes both user and paired assistant events.
            with patch.dict(os.environ, {"ANGELA_TELEGRAM_MIND_USER_ID": "42"}):
                life.forget(identity, owner.telegram_session, user_source)
            snap_after = mind.store.snapshot()
            self.assertFalse(any(e.kind in {"dialogue.delivered", "dialogue.assistant"} for e in snap_after.events))
        finally:
            await mind.close()

    def test_standalone_assistant_turn_persists_across_restart_and_memory_notes_auto_flush(self) -> None:
        now = 1_700_000_000.0
        owner = PersonalOwner("42")
        identity = PlatformIdentity("telegram", "42")
        ctx_path = self.home / "recent.sqlite"

        buf1 = ConversationSessionBuffer(
            20,
            recent_store=RecentContextStore(ctx_path, clock=lambda: now),
            personal_owner=owner,
        )
        buf1.add_delivered_assistant_turn(
            identity,
            owner.telegram_session,
            "さっきの続き、考えてみたわ。",
            reply_id="checkin:999",
            delivered_at=now,
        )
        buf1.close()

        buf2 = ConversationSessionBuffer(
            20,
            recent_store=RecentContextStore(ctx_path, clock=lambda: now + 10),
            personal_owner=owner,
        )
        turns = buf2.get_for(identity, owner.telegram_session)
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0].role, "assistant")
        self.assertEqual(turns[0].content, "さっきの続き、考えてみたわ。")
        buf2.close()

        # MemoryNotes auto_flush writes atomically to disk immediately (crash-safe).
        notes_path = self.home / "memory_notes.json"
        notes = MemoryNotes(notes_path, "42", auto_flush=True)
        res = notes.upsert(
            {"id": "exam", "revision": 0, "kind": "user_fact", "content": "12/13に日本大の面接がある。", "source_ids": ["s1"]},
            {"s1"},
            fact_sources={"s1"},
        )
        self.assertEqual(res["status"], "ok")
        self.assertTrue(notes_path.exists())
        reloaded = MemoryNotes(notes_path, "42")
        snap = reloaded.snapshot_notes()
        self.assertEqual(len(snap), 1)
        self.assertEqual(snap[0]["id"], "exam")

    async def test_proactive_notebook_memory_notes_self_todos_and_previous_speech_wiring(self) -> None:
        now = [datetime(2026, 12, 10, 13, 0, tzinfo=ZoneInfo("Asia/Tokyo")).timestamp()]
        seen_requests: list[dict] = []

        notes_store = MemoryNotes(self.home / "memory_notes.json", "42", auto_flush=True)
        notes_store.upsert(
            {"id": "pref", "revision": 0, "kind": "user_fact", "content": "東理大が第一志望。", "source_ids": ["u0"]},
            {"u0"},
            fact_sources={"u0"},
        )

        async def provider(req):
            seen_requests.append(req)
            src = next(s["id"] for s in req["sources"] if s["evidence_type"] == "user_report")
            return ThoughtDraft(
                note=NoteDraft(
                    text="面接対策の進捗を気にかけている。",
                    utterance="面接の練習、少しだけ一緒にやってみる？",
                    links=[src],
                ),
                scheduled_task=ScheduledTaskDraft(
                    action="add",
                    goal="面接想定質問リストを整理する",
                    interval_seconds=1800,
                    delay_seconds=600,
                ),
                revisit_after=600.0,
            )

        mind = MindRuntime(
            self.home,
            owner="desktop:local",
            provider=provider,
            clock=lambda: now[0],
            min_interval=0.0,
            memory_notes=notes_store,
        )
        with patch("services.mind.runtime.role_background", return_value=("rev1", "アンジェラ")):
            await mind.start(background=False)
        try:
            owner = PersonalOwner("42")
            life = SharedPersonalLife(mind, owner)
            identity = PlatformIdentity("telegram", "42")
            with patch.dict(
                os.environ,
                {
                    "ANGELA_TELEGRAM_MIND_USER_ID": "42",
                    "ANGELA_MIND_PROACTIVE_SETTLE_SECONDS": "0",
                    "ANGELA_MIND_CONTACT_COOLDOWN_SECONDS": "3600",
                },
            ):
                life.command(["on"])
                mind.store.append_event("desktop.dialogue", "u1", "dialogue.delivered", "面接が近い。", audience="local")
                self.assertTrue(await mind.step())

                # 1) MindRuntime received consolidated_memory_notes and self_todos.
                self.assertTrue(seen_requests)
                self.assertEqual(seen_requests[-1]["consolidated_memory_notes"][0]["id"], "pref")
                self.assertIn("self_todos", seen_requests[-1])

                # 2) Self-scheduled todo was created in ScheduledWork.
                todos = mind.work.list(origin="self", status="active")
                self.assertEqual(len(todos), 1)
                self.assertIn("面接想定質問", todos[0]["goal"])

                # 3) Proactive note was staged in ProactiveNotebook and delivered through it.
                self.assertEqual(len(mind.proactive.list_private_notes(status="staged")), 1)
                send = AsyncMock()
                delivered = await life.deliver_thought(
                    _Room(7, 42),
                    can_send=lambda _: True,
                    busy=lambda _: False,
                    send=send,
                )
                self.assertTrue(delivered)
                send.assert_awaited_once_with(_Room(7, 42), "面接の練習、少しだけ一緒にやってみる？")
                self.assertEqual(len(mind.proactive.list_private_notes(status="delivered")), 1)

                # 4) SharedPersonalLife.writer_previous_speech now returns remote-safe speech for Telegram!
                prev = life.writer_previous_speech(identity, owner.telegram_session)
                self.assertEqual(prev, "面接の練習、少しだけ一緒にやってみる？")

                # 5) Foreground sandbox result projection is accepted and remains remote-safe.
                life.record_sandbox_result(
                    identity,
                    owner.telegram_session,
                    execution_id="exec-fg-1",
                    summary="status=ok exit_code=0\nhello",
                )
                self.assertTrue(
                    any(e.producer == "sandbox.gateway" and e.source_id == "fg:exec-fg-1" for e in mind.store.snapshot().events)
                )
        finally:
            await mind.close()


if __name__ == "__main__":
    unittest.main()
