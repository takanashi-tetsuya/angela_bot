"""A completed host diagnostic is narrated locally, never executed by the model."""
import asyncio
import json
import os
import unittest
import httpx
from unittest.mock import AsyncMock, patch

from packages.protocol.contracts.identity import PlatformIdentity
from services.core.chatbot import host_diagnostics as diagnostics
from services.mind.local_text import LocalThoughtText, LocalTextRoute


class DiagnosticNarrationTests(unittest.TestCase):
    def setUp(self):
        self.identity = PlatformIdentity("desktop", "local")
        self.key = "desktop:local:session:default"
        self.request = "GPUのメモリ使用量を見て"
        self.result = diagnostics.DiagnosticResult(True, "GPU: 22398 MiB / 24576 MiB")

    def test_exact_match_still_calls_language_model_after_one_tool(self):
        with patch.dict(os.environ, {"ANGELA_HOST_DIAGNOSTICS": "1"}, clear=True), \
                patch.object(diagnostics, "_execute", return_value=self.result) as execute, \
                patch.object(diagnostics, "_model_choice", new=AsyncMock()) as select, \
                patch.object(diagnostics, "_narrate", new=AsyncMock(return_value="かなり使われているわね。")) as narrate:
            reply = asyncio.run(diagnostics.diagnostic_reply(self.identity, self.request, self.key))
            self.assertIn("かなり使われているわね。", reply)
            self.assertIn(self.result.evidence, reply)
            self.assertTrue(reply.narrated)
            execute.assert_called_once_with("gpu_usage")
            select.assert_not_awaited()
            narrate.assert_awaited_once_with(self.request, "gpu_usage", self.result.evidence)

    def test_model_receives_current_request_and_measured_result_only(self):
        class Model:
            def __init__(self, answer):
                self.answer = answer
            async def complete_local_text(self, messages, schema, max_tokens):
                self.messages = messages
                self.schema = schema
                return self.answer
        model = Model({"reply": "顕存をかなり使っているようね。"})
        reply = asyncio.run(diagnostics._narrate(self.request, "gpu_usage", self.result.evidence, model))
        self.assertEqual(reply, model.answer["reply"])
        self.assertEqual(len(model.messages), 2)
        self.assertEqual(json.loads(model.messages[1]["content"]), {"request": self.request, "diagnostic": "gpu_usage", "measured_result": self.result.evidence})
        self.assertFalse(model.schema.model_json_schema()["additionalProperties"])
        for invalid in ({"reply": "100%よ。"}, {"reply": "English only"}, {"reply": "確認よ。", "command": "anything"}):
            with self.assertRaises(ValueError):
                asyncio.run(diagnostics._narrate(self.request, "gpu_usage", self.result.evidence, Model(invalid)))

    def test_narration_uses_local_http_model_without_tool_payload(self):
        seen = []
        def endpoint(request):
            body = json.loads(request.content)
            seen.append(body)
            self.assertEqual(str(request.url), "http://127.0.0.1:8080/v1/chat/completions")
            self.assertEqual(body["model"], "Qwen4-test")
            self.assertEqual(body["chat_template_kwargs"], {"enable_thinking": False})
            self.assertNotIn("tools", body)
            self.assertEqual(body["response_format"]["json_schema"]["name"], "DiagnosticNarration")
            return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"reply": "かなり使用しているわね。"}, ensure_ascii=False)}}]})
        model = LocalThoughtText(LocalTextRoute("http://127.0.0.1:8080/v1", "Qwen4-test", ""), transport=httpx.MockTransport(endpoint))
        with self.assertLogs("services.mind.local_text", level="INFO") as logs:
            self.assertEqual(asyncio.run(diagnostics._narrate(self.request, "gpu_usage", self.result.evidence, model)), "かなり使用しているわね。")
        self.assertEqual(len(seen), 1)
        self.assertIn("model=Qwen4-test schema=DiagnosticNarration", logs.output[0])

    def test_unavailable_model_keeps_facts_and_never_repeats_tool(self):
        with patch.dict(os.environ, {"ANGELA_HOST_DIAGNOSTICS": "1"}, clear=True), \
                patch.object(diagnostics, "_execute", return_value=self.result) as execute, \
                patch.object(diagnostics, "_narrate", new=AsyncMock(side_effect=ValueError("unavailable"))):
            self.assertEqual(asyncio.run(diagnostics.diagnostic_reply(self.identity, self.request, self.key)), self.result.evidence)
            execute.assert_called_once()

    def test_failed_diagnostic_and_denied_user_do_not_call_narration(self):
        with patch.object(diagnostics, "_narrate", new=AsyncMock()) as narrate, \
                patch.object(diagnostics, "_execute", return_value=diagnostics.DiagnosticResult(False, "診断失敗")) as execute:
            with patch.dict(os.environ, {}, clear=True):
                self.assertIn("not authorized", asyncio.run(diagnostics.diagnostic_reply(self.identity, self.request, self.key)))
                execute.assert_not_called()
            with patch.dict(os.environ, {"ANGELA_HOST_DIAGNOSTICS": "1"}, clear=True):
                self.assertEqual(asyncio.run(diagnostics.diagnostic_reply(self.identity, self.request, self.key)), "診断失敗")
            narrate.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
