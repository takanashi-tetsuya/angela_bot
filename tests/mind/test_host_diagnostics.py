"""Fixed host diagnostics use only the interactive, user-authorized gateway route."""
import asyncio
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from packages.protocol.contracts.identity import PlatformIdentity
from services.core.chatbot import host_diagnostics
from services.tool_gateway.command_executor import Outcome
from services.tool_gateway.policy_engine import Command, load_policy, INTERACTIVE_DIAGNOSTICS
from services.tool_gateway.server import GatewaySession
from services.tool_gateway.task_execution import _normalize_grants


class HostDiagnosticsTests(unittest.TestCase):
    def test_authorization_is_opt_in_and_private_owner_only(self):
        cases = [
            (PlatformIdentity("desktop", "local"), "desktop:local:session:default", True),
            (PlatformIdentity("console", "local"), "console:local:session:default", True),
            (PlatformIdentity("telegram", "42"), "telegram:42:root:42", True),
            (PlatformIdentity("telegram", "43"), "telegram:43:root:43", False),
            (PlatformIdentity("telegram", "42"), "telegram:-100:root:42", False),
            (PlatformIdentity("telegram", "group:-100:root:42"), "telegram:-100:root:group:-100:root:42", False),
            (PlatformIdentity("qq", "42"), "qq:42", False),
            (PlatformIdentity("desktop", "someone"), "desktop:someone:session:default", False),
        ]
        with patch.dict(os.environ, {"ANGELA_HOST_DIAGNOSTICS": "1",
                                    "ANGELA_HOST_DIAGNOSTICS_TELEGRAM_USER_ID": "42",
                                    "TELEGRAM_WHITELIST_ENABLED": "true", "TELEGRAM_ALLOWED_USERS": "42,43"}, clear=True):
            with patch.object(host_diagnostics, "_execute", return_value=host_diagnostics.DiagnosticResult(True, "fixture result")) as execute, patch.object(host_diagnostics, "_narrate", new=AsyncMock(return_value="確認したわ。")) as narrate:
                for identity, key, allowed in cases:
                    with self.subTest(identity=identity):
                        execute.reset_mock()
                        narrate.reset_mock()
                        reply = asyncio.run(host_diagnostics.diagnostic_reply(identity, "/diag gpu", key))
                        if allowed:
                            self.assertIn("確認したわ。", reply)
                            self.assertIn("fixture result", reply)
                            narrate.assert_awaited_once_with("/diag gpu", "gpu_usage", "fixture result")
                            execute.assert_called_once_with("gpu_usage")
                        else:
                            self.assertIn("許可されていない", reply)
                            execute.assert_not_called()
                            narrate.assert_not_awaited()
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(host_diagnostics._authorized(cases[0][0], cases[0][1]))

    def test_no_arbitrary_command_or_quoted_instruction(self):
        self.assertEqual(host_diagnostics._intent("幫我查看顯存"), "gpu")
        self.assertEqual(host_diagnostics._intent("幫我查一下gpu狀況"), "gpu")
        self.assertEqual(host_diagnostics._intent("GPUのメモリ使用量を見て"), "gpu")
        self.assertEqual(host_diagnostics._intent("請檢查內存"), "ram")
        self.assertEqual(host_diagnostics._intent("你能在我的電腦上執行命令嗎？"), "help")
        for text in ("請翻譯「幫我查看顯存」", "幫我查看顯存; uname -a", "執行 bash", "/diag gpu --extra",
                     "/diag gpu; anything", "/diag gpu\nanything", "請刪除檔案", "wget example.org"):
            self.assertNotIn(host_diagnostics._intent(text), host_diagnostics.TOOLS)

    def test_fixed_policy_rejects_arguments_and_autonomous_grants(self):
        policy = load_policy()
        for name in INTERACTIVE_DIAGNOSTICS:
            command = policy.command(name)
            self.assertEqual(command.level, "L0")
            self.assertEqual(command.sandbox, "local")
            with self.assertRaises(ValueError):
                policy.command(name, {"argv": ["anything"]})
            with self.assertRaises(ValueError):
                Command(name, ("/usr/bin/bash",), "local")
            with self.assertRaises(ValueError):
                _normalize_grants([{"name": name, "arguments": {}}], policy)

    def test_gateway_requires_opt_in_and_invokes_only_fixed_readonly_module(self):
        from services.tool_gateway import command_executor
        import sys
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            session = GatewaySession(workspace=root / "work", audit_path=root / "audit")
            with patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(ValueError):
                    session.request("gpu_usage")
            with patch.dict(os.environ, {"ANGELA_HOST_DIAGNOSTICS": "1", "SSH_AUTH_SOCK": "secret"}, clear=True):
                with patch.object(command_executor, "_run", return_value=Outcome("fixture", 0)) as run:
                    self.assertEqual(session.request("gpu_usage")["payload"]["status"], "ok")
                    self.assertEqual(run.call_args.args[0], (sys.executable, "-I", "-B", "-m", "services.tool_gateway.native_diagnostics", "gpu_usage"))
                    self.assertNotIn("SSH_AUTH_SOCK", run.call_args.kwargs["env"])
                    with self.assertRaises(ValueError):
                        session.request("gpu_usage", {"argv": ["anything"]})
                    self.assertEqual(run.call_count, 1)
                with patch.object(command_executor, "_run", return_value=Outcome("bad", 1)) as run:
                    self.assertEqual(session.request("gpu_usage")["payload"]["status"], "error")
                    run.assert_called_once()
            session.close()

    def test_gateway_result_not_model_text_is_returned(self):
        mock = Mock()
        mock.request.return_value = {"type": "tool.result", "payload": {
            "name": "gpu_usage", "level": "L0", "status": "ok", "exit_code": 0, "output": "123 MiB"}}
        with patch.object(host_diagnostics, "GatewayClient", return_value=mock):
            result = host_diagnostics._execute("gpu_usage")
            self.assertTrue(result.ok)
            self.assertIn("123 MiB", result.evidence)
            mock.request.assert_called_once_with("gpu_usage", {})
            mock.close.assert_called_once()
        mock.request.return_value["payload"]["status"] = "error"
        with patch.object(host_diagnostics, "GatewayClient", return_value=mock):
            result = host_diagnostics._execute("gpu_usage")
            self.assertFalse(result.ok)
            self.assertIn("実行できなかった", result.evidence)


if __name__ == "__main__":
    unittest.main()
