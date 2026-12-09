import json
import os
import unittest
from unittest.mock import Mock, AsyncMock, patch

import httpx

from services.core.chatbot.host_diagnostics import DiagnosticResult, diagnostic_reply
from services.core.chatbot.reviewed_diagnostics_agent import agent_reply, review_proposal
from services.mind.local_text import LocalTextRoute, LocalThoughtText
from services.tool_gateway.policy_engine import DIAGNOSTICS, Policy
from packages.protocol.contracts.identity import PlatformIdentity


class ReviewTests(unittest.IsolatedAsyncioTestCase):
    def test_review_is_exact_and_operator_policy_can_narrow(self):
        argv = list(DIAGNOSTICS["gpu_usage"])
        self.assertEqual(review_proposal({"argv": argv, "reason": "Current GPU status"}, ["gpu_usage"]), "gpu_usage")
        for value in (argv + ["extra"], argv[:1], list(DIAGNOSTICS["cpu_load"]), ["unknown"]):
            self.assertIsNone(review_proposal({"argv": value, "reason": "Check"}, ["gpu_usage"]))
        with patch("services.core.chatbot.reviewed_diagnostics_agent.load_policy",
                   return_value=Policy(frozenset(), 60, "local")):
            self.assertIsNone(review_proposal({"argv": argv, "reason": "Check"}, ["gpu_usage"]))

    async def test_native_observation_matches_call_and_final_disables_tools(self):
        calls = []
        result = "Fixture GPU; VRAM 22000 MiB"
        def endpoint(request):
            body = json.loads(request.content)
            calls.append(body)
            if len(calls) == 1:
                return httpx.Response(200, json={"choices": [{"finish_reason": "tool_calls", "message": {
                    "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "propose_diagnostic",
                     "arguments": json.dumps({"argv": list(DIAGNOSTICS["gpu_usage"]), "reason": "GPU status"})}}]}}]})
            self.assertEqual(body["messages"][-1]["role"], "tool")
            self.assertEqual(body["messages"][-1]["tool_call_id"], "call_1")
            self.assertIn(result, body["messages"][-1]["content"])
            self.assertEqual(body["tool_choice"], "none")
            return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": "確認したわ。"}}]})
        model = LocalThoughtText(LocalTextRoute("http://127.0.0.1:8080/v1", "Qwen4-test", ""), transport=httpx.MockTransport(endpoint))
        execute = Mock(return_value=DiagnosticResult(True, result))
        reply = await agent_reply("Check my GPU", ["gpu_usage"], execute, model=model)
        execute.assert_called_once_with("gpu_usage")
        self.assertTrue(reply.narrated)
        self.assertIn(result, reply)
        self.assertEqual(len(calls), 2)

    async def test_unregistered_proposal_never_executes(self):
        def endpoint(request):
            return httpx.Response(200, json={"choices": [{"finish_reason": "tool_calls", "message": {
                "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "propose_diagnostic",
                 "arguments": json.dumps({"argv": ["unknown"], "reason": "Query"})}}]}}]})
        model = LocalThoughtText(LocalTextRoute("http://127.0.0.1:8080/v1", "model", ""), transport=httpx.MockTransport(endpoint))
        execute = Mock()
        reply = await agent_reply("Check my GPU", ["gpu_usage"], execute, model=model)
        self.assertIn("No operation executed", reply)
        execute.assert_not_called()

    async def test_existing_authorization_and_slash_bypass_remain(self):
        owner = PlatformIdentity("desktop", "local")
        key = "desktop:local:session:default"
        with patch.dict(os.environ, {"ANGELA_HOST_DIAGNOSTICS":"1","ANGELA_REVIEWED_DIAGNOSTIC_AGENT":"1"}, clear=True), \
             patch("services.core.chatbot.reviewed_diagnostics_agent.agent_reply", new=AsyncMock(return_value="fixture")) as agent, \
             patch("services.core.chatbot.host_diagnostics._execute", return_value=DiagnosticResult(True, "raw")) as execute:
            self.assertEqual(await diagnostic_reply(owner, "幫我查看顯存", key), "fixture")
            self.assertEqual(agent.await_args.args[:2], ("幫我查看顯存", ("gpu_usage",)))
            self.assertEqual(await diagnostic_reply(owner, "/diag gpu", key), "raw")
            self.assertEqual(agent.await_count, 1)
            self.assertIn("not authorized", await diagnostic_reply(PlatformIdentity("desktop", "other"), "幫我查看顯存", key))
            execute.assert_called_once_with("gpu_usage")
