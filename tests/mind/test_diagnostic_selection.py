"""A local model selects a single fixed tool, never an executable or arguments."""
import asyncio
import os
import unittest
from unittest.mock import AsyncMock, patch

from packages.protocol.contracts.identity import PlatformIdentity
from services.core.chatbot import host_diagnostics as diagnostics


class DiagnosticSelectionTests(unittest.TestCase):
    def test_explicit_read_only_candidate_boundaries(self):
        self.assertEqual(diagnostics._candidates("幫我看看我這台電腦的GPU是不是快滿了"), ("gpu",))
        self.assertEqual(diagnostics._candidates("請你看看我的電腦為什麼很慢"), ("cpu", "ram", "gpu", "disk"))
        for text in ("幫我看看GPU和RAM", "幫我看看GPU; sudo something", "幫我查看GPU然後刪除檔案",
                     "請翻譯「幫我看看GPU」", "能否執行命令", "幫我看看 /etc", "GPU是什麼"):
            self.assertEqual(diagnostics._candidates(text), ())

    def test_model_returns_only_allowed_enum(self):
        class Fake:
            def __init__(self, answer):
                self.answer = answer
                self.messages = None
            async def complete_local_text(self, messages, schema, max_tokens):
                self.messages = messages
                self.schema = schema
                return self.answer
        text = "請你看看我的電腦為什麼很慢"
        fake = Fake({"operation": "cpu"})
        self.assertEqual(asyncio.run(diagnostics._model_choice(text, ("cpu", "ram"), fake)), "cpu")
        self.assertEqual(len(fake.messages), 2)
        self.assertEqual(fake.messages[-1]["content"], text)
        self.assertEqual(fake.schema.model_json_schema()["additionalProperties"], False)
        for result in ({"operation": "gpu"}, {"operation": "none"}):
            self.assertIsNone(asyncio.run(diagnostics._model_choice(text, ("cpu",), Fake(result))))
        for result in ({"operation": "bash"}, {"operation": "cpu", "argv": ["bash"]}):
            with self.assertRaises(ValueError):
                asyncio.run(diagnostics._model_choice(text, ("cpu",), Fake(result)))

    def test_authorized_natural_request_selects_then_runs_exactly_one_tool(self):
        who = PlatformIdentity("desktop", "local")
        message = "幫我看看我這台電腦的GPU是不是快滿了"
        key = "desktop:local:session:default"
        with patch.dict(os.environ, {"ANGELA_HOST_DIAGNOSTICS": "1"}, clear=True):
            with patch.object(diagnostics, "_model_choice", new=AsyncMock(return_value="gpu")) as choose:
                with patch.object(diagnostics, "_execute", return_value=diagnostics.DiagnosticResult(True, "fixture result")) as execute, patch.object(diagnostics, "_narrate", new=AsyncMock(return_value="確認したわ。")) as narrate:
                    result = asyncio.run(diagnostics.diagnostic_reply(who, message, key))
                    self.assertIn("確認したわ。", result)
                    self.assertIn("fixture result", result)
                    narrate.assert_awaited_once_with(message, "gpu_usage", "fixture result")
                    choose.assert_awaited_once_with(message, ("gpu",))
                    execute.assert_called_once_with("gpu_usage")

    def test_failure_unsupported_and_denied_never_execute(self):
        who = PlatformIdentity("desktop", "local")
        text = "幫我看看我這台電腦的GPU是不是快滿了"
        with patch.object(diagnostics, "_execute") as execute:
            with patch.dict(os.environ, {}, clear=True):
                with patch.object(diagnostics, "_model_choice", new=AsyncMock()) as choose:
                    self.assertIn("not authorized", asyncio.run(diagnostics.diagnostic_reply(who, text, "desktop:local:session:default")))
                    choose.assert_not_awaited()
            with patch.dict(os.environ, {"ANGELA_HOST_DIAGNOSTICS": "1"}, clear=True):
                for side_effect in (RuntimeError("unavailable"), ValueError("invalid")):
                    with patch.object(diagnostics, "_model_choice", new=AsyncMock(side_effect=side_effect)):
                        result = asyncio.run(diagnostics.diagnostic_reply(who, text, "desktop:local:session:default"))
                        self.assertIn("No command was executed", result)
                with patch.object(diagnostics, "_model_choice", new=AsyncMock(return_value=None)):
                    self.assertIn("Specify one", asyncio.run(diagnostics.diagnostic_reply(who, text, "desktop:local:session:default")))
            execute.assert_not_called()


if __name__ == "__main__":
    unittest.main()
