"""One operator-pinned sandbox test: preview, explicit approval, and receipt."""
import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from packages.protocol.contracts.identity import PlatformIdentity
from services.core.chatbot import reviewed_test
from services.core.personal_session_state import PersonalSessionState
from services.tool_gateway import command_executor
from services.tool_gateway.command_executor import Outcome
from services.tool_gateway.policy_engine import load_policy
from services.tool_gateway.server import GatewaySession
from services.tool_gateway.task_execution import _normalize_grants

SOURCE = "import unittest\nclass T(unittest.TestCase):\n def test_add(self): self.assertEqual(1+2,3)\n"
DIGEST = sha256(SOURCE.encode()).hexdigest()
NAME = "reviewed_run_test"
ENV = {"ANGELA_REVIEWED_TESTS": "1", "ANGELA_REVIEWED_TEST_FILE": "test_example.py",
       "ANGELA_REVIEWED_TEST_SHA256": DIGEST, "ANGELA_HOST_DIAGNOSTICS": "1"}


class GatewayReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.work = self.root / "work"
        self.work.mkdir(mode=0o700)
        self.file = self.work / "test_example.py"
        self.file.write_text(SOURCE)
        self.clock = 0
        self.gate = GatewaySession(workspace=self.work, audit_path=self.root / "audit", reviewer=lambda _: True, clock=lambda: self.clock)

    def tearDown(self):
        self.gate.close()
        self.tmp.cleanup()

    def test_requires_config_no_arguments_and_no_autonomous_grant(self):
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(ValueError):
            self.gate.request(NAME)
        with patch.dict(os.environ, ENV, clear=True):
            for args in ({"path": "another.py"}, {"argv": ["bash"]}, {"content": SOURCE}):
                with self.assertRaises(ValueError):
                    self.gate.request(NAME, args)
            with self.assertRaises(ValueError):
                _normalize_grants([{"name": NAME, "arguments": {}}], load_policy())

    def test_preview_approval_receipt_no_unapproved_execution_or_replay(self):
        with patch.dict(os.environ, ENV, clear=True), patch.object(command_executor, "podman_environment", return_value={}), \
                patch.object(command_executor, "_run", return_value=Outcome("test_add ... ok", 0)) as run:
            preview = self.gate.request(NAME)["payload"]
            self.assertEqual(preview["level"], "L2")
            self.assertEqual(preview["argv"], ["python", "-m", "unittest", "test_example.py", "sha256:" + DIGEST])
            run.assert_not_called()
            result = self.gate.decide(preview["request_id"], True)["payload"]
            self.assertEqual((result["status"], result["exit_code"]), ("ok", 0))
            self.assertEqual(json.loads(run.call_args.kwargs["input_data"]), {"entry": "test_example.py", "files": {"test_example.py": SOURCE}})
            self.assertIn("--network=none", run.call_args.args[0])
            self.assertNotIn("--privileged", run.call_args.args[0])
            with self.assertRaises(ValueError):
                self.gate.decide(preview["request_id"], True)
            run.assert_called_once()
            audit = [json.loads(line) for line in (self.root / "audit").read_text().splitlines()]
            self.assertIn("approval_requested", [x["action"] for x in audit])
            self.assertIn("approved", [x["action"] for x in audit])
            outcome = next(x for x in audit if x["action"] == "ok")
            self.assertIn("output_sha256", outcome)
            self.assertNotIn("output", outcome)

    def test_decline_expiry_digest_change_and_revocation_never_run(self):
        with patch.dict(os.environ, ENV, clear=True), patch.object(command_executor, "podman_environment", return_value={}), patch.object(command_executor, "_run") as run:
            pending = self.gate.request(NAME)["payload"]
            self.assertEqual(self.gate.decide(pending["request_id"], False)["payload"]["status"], "denied")
            pending = self.gate.request(NAME)["payload"]
            self.clock += 61
            with self.assertRaises(ValueError):
                self.gate.decide(pending["request_id"], True)
            pending = self.gate.request(NAME)["payload"]
            self.file.write_text(SOURCE + "\n# edited")
            self.assertEqual(self.gate.decide(pending["request_id"], True)["payload"]["status"], "error")
            with self.assertRaises(ValueError):
                self.gate.request(NAME)
            self.file.write_text(SOURCE)
            pending = self.gate.request(NAME)["payload"]
            os.environ["ANGELA_REVIEWED_TESTS"] = "0"
            self.assertEqual(self.gate.decide(pending["request_id"], True)["payload"]["status"], "denied")
            run.assert_not_called()


class ChatReviewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.flow = reviewed_test.ReviewedTestFlow()
        self.owner = PlatformIdentity("telegram", "42")
        self.room = "telegram:42:root:42"
        self.other = PlatformIdentity("telegram", "43")
        self.client = Mock()
        self.request_id = "a" * 32
        self.client.request.return_value = {"type": "tool.approval_requested", "payload": {
            "request_id": self.request_id, "name": NAME, "level": "L2",
            "argv": ["python", "-m", "unittest", "test_example.py", "sha256:" + DIGEST]}}
        self.client.decide.return_value = {"type": "tool.result", "payload": {
            "request_id": self.request_id, "name": NAME, "level": "L2", "status": "ok", "output": "test_add ... ok", "exit_code": 0}}
        self.env = {**ENV, "ANGELA_HOST_DIAGNOSTICS_TELEGRAM_USER_ID": "42", "TELEGRAM_WHITELIST_ENABLED": "true", "TELEGRAM_ALLOWED_USERS": "42,43"}

    async def asyncTearDown(self):
        await self.flow.close()

    async def test_explicit_natural_request_model_proposal_and_human_decision(self):
        with patch.dict(os.environ, self.env, clear=True), patch.object(reviewed_test, "GatewayClient", return_value=self.client), \
                patch.object(reviewed_test, "_choose", new=AsyncMock(return_value=True)) as choose:
            reply = await self.flow.reply(self.owner, "登録済みのテストを実行して", self.room)
            choose.assert_awaited_once()
            self.assertIn("/test_approve " + self.request_id, reply)
            self.assertIn(DIGEST, reply)
            self.client.decide.assert_not_called()
            self.assertIn("許可されていない", await self.flow.reply(self.other, "/test_approve " + self.request_id, "telegram:43:root:43"))
            self.assertIn("許可されていない", await self.flow.reply(self.owner, "/test_approve " + self.request_id, "telegram:-100:root:42"))
            self.client.decide.assert_not_called()
            reply = await self.flow.reply(self.owner, "/test_approve " + self.request_id, self.room)
            self.assertIn("test_add ... ok", reply)
            self.client.decide.assert_called_once_with(self.request_id, True)
            self.assertIn("未使用", await self.flow.reply(self.owner, "/test_approve " + self.request_id, self.room))
            self.client.close.assert_called_once()

    async def test_registered_review_is_observed_in_core_session_without_sensitive_content(self):
        state = PersonalSessionState()
        with patch.dict(os.environ, self.env, clear=True), patch.object(reviewed_test, "GatewayClient", return_value=self.client):
            with state.admission(allowed=True, send=AsyncMock()) as (send, settle):
                preview = await self.flow.reply(self.owner, "/test_review", self.room)
                await send(preview)
                settle(True)
            self.client.decide.assert_not_called()
            with state.admission(allowed=True, send=AsyncMock()) as (send, settle):
                result = await self.flow.reply(self.owner, "/test_approve " + self.request_id, self.room)
                await send(result)
                settle(True)
            phases = [event.phase for event in state.snapshot()[0]]
            self.assertEqual(phases, ["admitted", "registered_test_approval_requested", "transport_ack", "handled",
                                      "admitted", "registered_test_review_submitted", "registered_test_completed",
                                      "transport_ack", "handled"])
            self.assertNotIn(self.request_id, repr(state.snapshot()))
            self.assertNotIn(DIGEST, repr(state.snapshot()))

    async def test_inconsistent_denial_receipt_is_not_reported_as_completion(self):
        state = PersonalSessionState()
        with patch.dict(os.environ, self.env, clear=True), patch.object(reviewed_test, "GatewayClient", return_value=self.client):
            await self.flow.reply(self.owner, "/test_review", self.room)
            with state.admission(allowed=True, send=AsyncMock()) as (_, settle):
                reply = await self.flow.reply(self.owner, "/test_deny " + self.request_id, self.room)
                settle(True)
            self.assertIn("確認できなかった", reply)
            self.assertEqual([event.phase for event in state.snapshot()[0]],
                             ["admitted", "registered_test_review_submitted", "registered_test_result_unconfirmed", "handled"])
            self.client.decide.assert_called_once_with(self.request_id, False)

    async def test_no_model_on_unrelated_and_no_execution_without_review(self):
        with patch.dict(os.environ, self.env, clear=True), patch.object(reviewed_test, "GatewayClient", return_value=self.client) as factory, \
                patch.object(reviewed_test, "_choose", new=AsyncMock(return_value=False)) as choose:
            self.assertIsNone(await self.flow.reply(self.owner, "執行 bash", self.room))
            self.assertIn("引数なし", await self.flow.reply(self.owner, "/test_review another.py", self.room))
            choose.assert_not_awaited()
            self.assertIn("確認できなかった", await self.flow.reply(self.owner, "執行已登記的測試", self.room))
            choose.assert_awaited_once()
            factory.assert_not_called()


if __name__ == "__main__":
    unittest.main()
