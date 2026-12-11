import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from services.mind.runtime import MindRuntime
from services.mind.scheduled_work import ScheduledWork, WorkResult


class ScheduledWorkTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.now = 3000.
        self.clock = lambda: self.now
        self.profile = patch("services.mind.runtime.role_background",
                             return_value=("test", "アンジェラ"))
        self.profile.start()
        self.addCleanup(self.profile.stop)
        self.calls = []

    async def start(self, callback=None):
        async def provider(work):
            self.calls.append(work)
            return WorkResult(checkpoint=f"下書き {work['runs'] + 1}",
                              disposition="continue" if work["runs"] == 0 else "review")
        runtime = MindRuntime(self.home, clock=self.clock, min_interval=0,
                              provider=lambda _: self.quiet(), work_provider=callback or provider)
        self.assertTrue(await runtime.start(background=False))
        self.addAsyncCleanup(runtime.close)
        return runtime

    async def quiet(self):
        return {"note": None, "revisit_after": 900}

    async def test_due_self_wake_resumes_angela_with_her_saved_checkpoint(self):
        from services.mind.deliberation import LocalThoughtModel

        inputs = []

        async def think(messages, schema, max_tokens):
            data = json.loads(messages[1]["content"])
            source = next(source for source in data["sources"] if source["evidence_type"] == "self_scheduled_wake"
                          and source["id"] in data["recent_inputs"])
            inputs.append(json.loads(source["text"]))
            text = "私が最初の三つの式を書いた。" if len(inputs) == 1 else "私が四つ目の式を書いた。"
            return {"note": {"text": text, "utterance": None, "links": [source["id"]]}, "revisit_after": 300}

        model = SimpleNamespace(complete_local_text=AsyncMock(side_effect=think))
        runtime = await self.start()
        key, _ = runtime.work.add_dialogue_task("数論を復習する", 300, delay=60, kind="text")
        await runtime.step()  # consume the startup profile event
        self.assertFalse(await runtime.step())
        runtime.provider = LocalThoughtModel(model)
        model.complete_local_text.assert_not_awaited()
        self.now += 60
        self.assertTrue(await runtime.step())
        self.now += 300
        self.assertTrue(await runtime.step())

        first, second = [call.args[0] for call in model.complete_local_text.await_args_list]
        self.assertIn("self-scheduled wake", first[0]["content"])
        self.assertIn("self-scheduled wake", second[0]["content"])
        first_input, second_input = inputs
        self.assertEqual(first_input["task_id"], key)
        self.assertEqual(second_input["task_id"], key)
        self.assertEqual(first_input["prior_notes"], "")
        self.assertEqual(second_input["prior_notes"], "私が最初の三つの式を書いた。")
        self.assertEqual(runtime.work.list(origin="self")[0]["runs"], 2)

    async def test_schedule_restart_missed_wakes_are_coalesced(self):
        runtime = await self.start()
        key = runtime.work.add("整数論の問題を考える", 300)
        self.assertTrue(await runtime.step())  # profile event first
        self.assertTrue(await runtime.step())  # scheduled task
        self.assertEqual(runtime.work.list()[0]["runs"], 1)
        self.assertFalse(await runtime.step())
        await runtime.close()
        self.now += 3600
        runtime = await self.start()
        self.assertTrue(await runtime.step())
        self.assertEqual(self.calls[-1]["checkpoint"], "下書き 1")
        row = runtime.work.list()[0]
        self.assertEqual(row["id"], key)
        self.assertEqual(row["runs"], 2)
        self.assertEqual(row["status"], "review")
        self.assertIsNone(runtime.work.due())

    async def test_pause_during_inference_rejects_stale_result(self):
        started = asyncio.Event()
        resume = asyncio.Event()

        async def provider(work):
            started.set()
            await resume.wait()
            return WorkResult(checkpoint="下書き", disposition="continue")

        runtime = await self.start(provider)
        key = runtime.work.add("数学", 300)
        await runtime.step()
        job = asyncio.create_task(runtime.step())
        await started.wait()
        external = ScheduledWork(runtime.work.path, clock=self.clock)
        self.assertTrue(external.set_status(key, "paused"))
        resume.set()
        self.assertFalse(await job)
        self.assertEqual(external.list()[0]["runs"], 0)
        self.assertIsNone(external.due())

    async def test_foreground_interrupt(self):
        started = asyncio.Event()

        async def provider(work):
            started.set()
            await asyncio.Event().wait()

        runtime = await self.start(provider)
        runtime.work.add("数学", 300)
        await runtime.step()
        job = asyncio.create_task(runtime.step())
        await started.wait()
        runtime.enter_foreground("chat")
        self.assertFalse(await job)
        self.assertEqual(runtime.work.list()[0]["runs"], 0)
        self.assertFalse(await runtime.step())
        runtime.leave_foreground("chat")
        self.assertIsNotNone(runtime.work.due())

    async def test_invalid_interval_and_cancel(self):
        runtime = await self.start()
        with self.assertRaises(ValueError):
            runtime.work.add("数学", 1)
        key = runtime.work.add("数学", 300, delay=600)
        self.assertIsNone(runtime.work.due())
        self.assertTrue(runtime.work.set_status(key, "cancelled"))
        self.assertFalse(runtime.work.set_status(key, "active"))
        self.now += 1000
        self.assertIsNone(runtime.work.due())

    async def test_shared_owner_can_manage_but_strangers_cannot(self):
        from packages.protocol.contracts.identity import PlatformIdentity
        from packages.protocol.contracts.personal_owner import PersonalOwner, DESKTOP_SESSION
        from services.core.chatbot.telegram_life import SharedPersonalLife
        from services.mind.scheduled_work import authorized_command
        runtime = await self.start()
        owner = PersonalOwner("42")
        life = SharedPersonalLife(runtime, owner)
        telegram = PlatformIdentity("telegram", "42")
        desktop = PlatformIdentity("desktop", "local")
        stranger = PlatformIdentity("telegram", "43")
        self.assertIn("管理できない", authorized_command(life, stranger, "telegram:43:root:43", "add 5 秘密"))
        self.assertFalse(runtime.work.list())
        self.assertIn("登録した", authorized_command(life, telegram, owner.telegram_session, "add 5 数学"))
        key = runtime.work.list()[0]["id"]
        self.assertIn(key, authorized_command(life, desktop, DESKTOP_SESSION, "list"))
        self.assertIn("管理できない", authorized_command(life, telegram, "telegram:42:1:42", "show " + key))
        self.assertIn("更新した", authorized_command(life, desktop, DESKTOP_SESSION, "pause " + key))
        self.assertIsNone(runtime.work.due())

    async def test_evidence_reaches_model_and_draft_history(self):
        from services.mind.work_evidence import WorkEvidence
        runtime = await self.start()
        key = runtime.work.add("数学", 300)
        store = WorkEvidence(runtime.work.path, clock=self.clock)
        eid = store.add(key, "owner document", "A preliminary claim")
        await runtime.step()
        self.assertTrue(await runtime.step())
        self.assertEqual(self.calls[-1]["evidence"][0]["id"], eid)
        history = store.drafts(key)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["checkpoint"], "下書き 1")

    async def test_reminder_does_not_use_model_budget(self):
        runtime = await self.start()
        key = runtime.work.add("予定", 300, delay=300, kind="reminder")
        runtime.budget.set_settings(runtime.owner, enabled=True, daily_llm_budget=0)
        self.assertFalse(await runtime.step())
        self.now += 300
        self.assertTrue(await runtime.step())
        row = runtime.work.list()[0]
        self.assertEqual(row["status"], "review")
        self.assertEqual(row["checkpoint"], "予定")
        self.assertEqual(runtime.work.claim_review_notice()["id"], key)
        self.assertFalse(self.calls)

    async def test_disabled_thinking_does_not_run_work(self):
        runtime = await self.start()
        runtime.work.add("数学", 300)
        settings = runtime.budget.set_settings(runtime.owner, enabled=False)
        runtime.settings_changed(settings)
        self.assertFalse(await runtime.step())
        self.assertFalse(self.calls)
