import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from packages.protocol.contracts.identity import PlatformIdentity
from packages.protocol.contracts.personal_owner import DESKTOP_SESSION, PersonalOwner
from services.mind.scheduled_work import ScheduledWork
from services.mind.task_facade import authorized_dispatch, natural_request


class Runtime:
    def __init__(self, file, clock):
        self.clock = clock
        self.work = ScheduledWork(file, clock=clock)
        self.active = True
        self.wakes = 0

    def wake(self):
        self.wakes += 1


class Life:
    def __init__(self, runtime, owner):
        self.runtime = runtime
        self.owner = owner

    def allows(self, identity, session):
        return self.owner.allows(identity, session)


class GoalFacadeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.file = Path(self.tmp.name) / "scheduled.sqlite"
        self.now = 1000.
        self.runtime = Runtime(self.file, lambda: self.now)
        self.owner = PersonalOwner("42")
        self.life = Life(self.runtime, self.owner)
        self.desktop = PlatformIdentity("desktop", "local")
        self.telegram = PlatformIdentity("telegram", "42")
        self.stranger = PlatformIdentity("telegram", "43")
        self.task_id = "a" * 32
        self.call = AsyncMock(return_value=[{
            "id": self.task_id, "goal": "監視", "state": "waiting",
            "secret": "PRIVATE_ARGUMENT",
        }])

    async def dispatch(self, text, identity=None, session=DESKTOP_SESSION):
        return await authorized_dispatch(self.life, identity or self.desktop, session, text, call=self.call)

    async def proposal(self, text):
        response = await self.dispatch(text)
        return response.split("/goals confirm ")[1].split()[0]

    def test_parse_explicit_requests(self):
        for request, expected in [
            ("每隔30分鐘研究數論", ("數論", 30)),
            ("每小時研究數論", ("數論", 60)),
            ("30分ごとに整数論を研究して", ("整数論", 30)),
            ("every hour research primes", ("primes", 60)),
            ("please every 3 days study algebra", ("algebra", 4320)),
        ]:
            self.assertEqual(natural_request(request), expected)
        for ordinary in ["今天想研究數論", "我不希望每小時研究", "what does every hour mean?", "研究",
                         "run sudo every 5 minutes"]:
            self.assertIsNone(natural_request(ordinary))

    async def test_confirm_once_and_across_owner_channels(self):
        key = await self.proposal("每隔30分鐘研究數論")
        self.assertEqual(self.runtime.work.list(), [])
        response = await self.dispatch("/goals confirm " + key, self.telegram, self.owner.telegram_session)
        self.assertIn("登録した", response)
        row, = self.runtime.work.list()
        self.assertEqual(row["goal"], "數論")
        self.assertEqual(row["interval_seconds"], 1800)
        self.assertEqual(self.runtime.wakes, 1)
        self.assertIn("使用済み", await self.dispatch("/goals confirm " + key))
        self.assertEqual(len(self.runtime.work.list()), 1)
        self.call.assert_not_awaited()

    async def test_invalid_or_expired_proposal(self):
        self.assertIn("5分から", await self.dispatch("/goals propose 1 数学"))
        key = await self.proposal("/goals propose 5 数学")
        self.now += 301
        self.assertIn("期限切れ", await self.dispatch("/goals confirm " + key))
        self.assertEqual(self.runtime.work.list(), [])
        key = await self.proposal("/goals propose 5 数学")
        self.life = Life(Runtime(self.file, lambda: self.now), self.owner)
        self.assertIn("期限切れ", await self.dispatch("/goals confirm " + key))
        self.assertEqual(self.runtime.work.list(), [])

    async def test_cancel_proposal_and_schedule(self):
        key = await self.proposal("/goals propose 5 数学")
        self.assertIn("取り消した", await self.dispatch("/goals decline " + key))
        self.assertIn("使用済み", await self.dispatch("/goals confirm " + key))
        key = await self.proposal("/goals propose 5 数学")
        reply = await self.dispatch("/goals confirm " + key)
        local = reply.split("local:")[1]
        self.assertIn("更新した", await self.dispatch("/goals pause local:" + local))
        self.assertEqual(self.runtime.work.list()[0]["status"], "paused")
        self.assertIn("更新した", await self.dispatch("/goals resume local:" + local))
        self.assertIn("更新した", await self.dispatch("/goals cancel local:" + local))
        self.assertEqual(self.runtime.work.list()[0]["status"], "cancelled")

    async def test_unified_listing_and_only_read_orchestrator(self):
        local = self.runtime.work.add("整数論", 300)
        response = await self.dispatch("/goals list")
        self.assertIn("local:" + local, response)
        self.assertIn("task:" + self.task_id, response)
        self.assertNotIn("PRIVATE_ARGUMENT", response)
        self.call.assert_awaited_once_with("list", limit=10)
        self.call.reset_mock()
        self.call.return_value = {
            "goal": "監視", "state": "waiting", "progress": {"total": 2, "finished": 1},
            "steps": [{"arguments": {"text": "PRIVATE_ARGUMENT"}}],
        }
        text = await self.dispatch("/goals show task:" + self.task_id)
        self.assertIn("1/2", text)
        self.assertNotIn("PRIVATE_ARGUMENT", text)
        self.call.assert_awaited_once_with("show", task_id=self.task_id)
        self.call.reset_mock()
        await self.dispatch("/goals pause task:" + self.task_id)
        await self.dispatch("/goals approve task:" + self.task_id)
        self.call.assert_not_awaited()

    async def test_offline_service_does_not_hide_local_tasks(self):
        local = self.runtime.work.add("数学", 300)
        self.call.side_effect = ConnectionError("secret detail")
        reply = await self.dispatch("/goals list")
        self.assertIn("local:" + local, reply)
        self.assertIn("接続できなかった", reply)
        self.assertNotIn("secret detail", reply)

    async def test_nonowners_and_groups_are_denied(self):
        key = await self.proposal("/goals propose 5 数学")
        self.assertIsNone(await self.dispatch("每隔30分鐘研究數論", self.stranger, "telegram:43:root:43"))
        self.assertIn("管理できない", await self.dispatch("/goals list", self.stranger, "telegram:43:root:43"))
        self.assertIn("管理できない", await self.dispatch("/goals confirm " + key, self.telegram, "telegram:42:1:42"))
        self.assertEqual(self.runtime.work.list(), [])
        self.call.assert_not_awaited()

    async def test_status_and_reminder_agenda_survive_restart(self):
        key = self.runtime.work.add("Read a book", 300, delay=120, kind="reminder")
        original = await self.dispatch("/goals list")
        self.assertIn("reminder", original)
        self.assertIn("1970-01-01T00:18+00:00", original)
        await self.dispatch("/goals pause local:" + key)
        self.runtime = Runtime(self.file, lambda: self.now)
        self.life = Life(self.runtime, self.owner)
        detail = await self.dispatch("/goals show local:" + key, self.telegram, self.owner.telegram_session)
        self.assertIn("paused", detail)
        self.assertIn("Next: —", detail)
        self.assertIn("reminder", detail)
        self.assertIn("更新した", await self.dispatch("/goals resume local:" + key))
        self.assertIn("active", await self.dispatch("/goals show local:" + key))
