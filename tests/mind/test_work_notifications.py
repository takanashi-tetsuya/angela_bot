import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from packages.protocol.contracts.personal_owner import PersonalOwner
from services.core.chatbot.telegram_life import SharedPersonalLife
from services.mind.scheduled_work import ScheduledWork, WorkResult


class WorkNoticeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.now = 36000.
        self.store = ScheduledWork(self.home / "work.sqlite", clock=lambda: self.now)
        self.runtime = SimpleNamespace(owner="desktop:local", active=True, home=self.home,
            work=self.store, clock=lambda: self.now, budget=SimpleNamespace(
                get_settings=lambda _: {"enabled": True, "silent": False, "busy": False}))
        self.life = SharedPersonalLife(self.runtime, PersonalOwner("42"))
        self.life._contact_marker().touch()
        self.room = SimpleNamespace(user_id=42, thread_id=0)
        env = patch.dict("os.environ", {"ANGELA_TELEGRAM_MIND_USER_ID": "42"})
        env.start()
        self.addCleanup(env.stop)
        quiet = patch("services.core.chatbot.telegram_life.waking_time_at", side_effect=lambda t, _: t)
        quiet.start()
        self.addCleanup(quiet.stop)
        self.messages = []

    def ready(self):
        key = self.store.add("private goal", 300)
        self.store.commit(self.store.due(), WorkResult(checkpoint="private draft", disposition="review"))
        return key

    async def send(self, room, text):
        self.messages.append(text)

    async def deliver(self, room=None, **kwargs):
        return await self.life.deliver_work_notice(room or self.room, can_send=lambda _: True,
            busy=lambda _: False, send=kwargs.get("send", self.send))

    async def test_review_once_and_private(self):
        key = self.ready()
        self.assertFalse(await self.deliver(SimpleNamespace(user_id=43, thread_id=0)))
        self.assertTrue(await self.deliver())
        self.assertIn(key, self.messages[0])
        self.assertNotIn("private", self.messages[0])
        self.now += 7200
        self.assertFalse(await self.deliver())

    async def test_self_wake_never_sends_a_review_notice(self):
        self.store.add_dialogue_task("private goal", 0, delay=0, kind="text")
        self.store.commit(self.store.due(), WorkResult(checkpoint="private draft", disposition="review"))
        self.assertFalse(await self.deliver())
        self.assertEqual(self.messages, [])

    async def test_failed_send_not_retried(self):
        self.ready()
        async def fail(room, text):
            raise OSError
        self.assertFalse(await self.deliver(send=fail))
        self.now += 7200
        self.assertFalse(await self.deliver())

    async def test_paused_contact(self):
        self.ready()
        self.life._contact_marker().unlink()
        self.assertFalse(await self.deliver())
        self.life._contact_marker().touch()
        self.assertTrue(await self.deliver())

    async def test_new_evidence_does_not_repeat_notice_for_same_run(self):
        from services.mind.work_evidence import WorkEvidence
        key = self.ready()
        self.assertTrue(await self.deliver())
        WorkEvidence(self.store.path).add(key, "owner", "more context")
        self.now += 7200
        self.assertFalse(await self.deliver())
