"""Phase 3 tests: PersonalDialogueTurn sandbox loop, Gateway-only bridge, receipt recovery, and context output budget."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

import httpx

from services.core.chatbot.context_compaction import (
    context_budget,
    estimate_tokens,
    sandbox_output_token_budget,
    summarize_command_output,
)
from services.core.chatbot.conversation import ChatTurn
from services.core.chatbot.public_search_agent import generate_with_public_tool
from services.core.personal_dialogue_turn import (
    DialogueAnswer,
    DialogueRead,
    PersonalDialogueTurn,
    ReadDecision,
    ReadIntent,
    ReadOutcome,
    SandboxObservation,
)
from services.core.sandbox_dialogue_bridge import GatewaySandboxBridge
from services.tool_gateway.approval_policy import OperatorApprovalSettings
from services.tool_gateway.codex_guard import ReviewVerdict
from services.tool_gateway.codex_sandbox import (
    DEFAULT_HELPER_PATH,
    HELPER_BASENAME,
    CodexSandboxConfig,
    CodexSandboxRunner,
    compute_file_sha256,
)
from services.tool_gateway.sandbox_gateway import SandboxGateway
from services.tool_gateway.task_ledger import transaction

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_live_runner() -> CodexSandboxRunner:
    for candidate in (
        DEFAULT_HELPER_PATH,
        REPO_ROOT / "third_party/codex/codex-rs/target/release" / HELPER_BASENAME,
        Path("/tmp/sandbox-test/workdir") / HELPER_BASENAME,
    ):
        if candidate.is_file() and not candidate.is_symlink() and os.access(candidate, os.X_OK):
            if shutil.which("bwrap") is None:
                break
            is_root = os.lstat(candidate).st_uid == 0
            return CodexSandboxRunner(
                CodexSandboxConfig(
                    helper_path=candidate,
                    expected_sha256=compute_file_sha256(candidate),
                    require_root_helper=is_root,
                    default_timeout_seconds=10.0,
                )
            )
    raise unittest.SkipTest("codex-linux-sandbox or bwrap not available")


class TestContextOutputBudget(unittest.TestCase):
    def test_summarize_command_output_preserves_head_tail_and_respects_token_budget(self) -> None:
        short, truncated = summarize_command_output("hello world", max_tokens=64)
        self.assertEqual(short, "hello world")
        self.assertFalse(truncated)

        lines = [f"line-{i:04d}: {'日本語テスト' if i % 10 == 0 else 'payload-data-value'}" for i in range(400)]
        big = "\n".join(lines) + "\nFINAL_TRACEBACK_MARKER: exit=1"
        summary, truncated = summarize_command_output(big, max_tokens=200)
        self.assertTrue(truncated)
        self.assertLessEqual(estimate_tokens(summary), 200)
        self.assertIn("line-0000", summary)
        self.assertIn("FINAL_TRACEBACK_MARKER: exit=1", summary)
        self.assertIn("omitted", summary)

    def test_sandbox_output_budget_aligns_below_compaction_trigger(self) -> None:
        capacity, trigger = context_budget()
        per_obs, per_turn = sandbox_output_token_budget(capacity)
        self.assertGreater(per_obs, 0)
        self.assertGreaterEqual(per_turn, per_obs)
        self.assertLess(per_turn, trigger)


class TestPersonalDialogueTurnSandboxLoop(unittest.IsolatedAsyncioTestCase):
    async def test_sandbox_capability_requires_explicit_handler_and_admission(self) -> None:
        # Not admitted -> accept() rejects SANDBOX_EXEC.
        read_only_turn = PersonalDialogueTurn((DialogueRead.MEMORY,))
        with self.assertRaises(ValueError):
            read_only_turn.accept(ReadIntent("s1", DialogueRead.SANDBOX_EXEC, '{"argv":["echo","hi"]}'))

        # Admitted without run_sandbox handler -> run() fails closed.
        sandbox_turn = PersonalDialogueTurn((DialogueRead.SANDBOX_EXEC,))
        provider = Mock(decide=AsyncMock(return_value=DialogueAnswer("done")))
        with self.assertRaises(ValueError):
            await sandbox_turn.run(provider, read_memory=AsyncMock(), read_public_name=AsyncMock())

    async def test_multi_step_failure_then_retry_and_approval_stops_loop(self) -> None:
        turn = PersonalDialogueTurn((DialogueRead.SANDBOX_EXEC,), max_sandbox_steps=3)
        step1 = ReadIntent("s1", DialogueRead.SANDBOX_EXEC, '{"argv":["false"]}')
        step2 = ReadIntent("s2", DialogueRead.SANDBOX_EXEC, '{"argv":["echo","fixed"]}')
        provider = Mock()
        provider.decide = AsyncMock(
            side_effect=[
                ReadDecision(step1, ""),
                ReadDecision(step2, ""),
                DialogueAnswer("Fixed on the second try."),
            ]
        )
        run_sandbox = AsyncMock(
            side_effect=[
                SandboxObservation(status="failed", execution_id="e1", exit_code=1, output="boom").to_dict(),
                SandboxObservation(status="ok", execution_id="e2", exit_code=0, output="fixed").to_dict(),
            ]
        )
        answer = await turn.run(
            provider,
            read_memory=AsyncMock(),
            read_public_name=AsyncMock(),
            run_sandbox=run_sandbox,
        )
        self.assertEqual(answer, "Fixed on the second try.")
        self.assertEqual(len(turn.outcomes), 2)
        self.assertEqual([o.result["status"] for o in turn.outcomes], ["failed", "ok"])

        # approval_required immediately disables further sandbox calls in the same turn.
        turn_wait = PersonalDialogueTurn((DialogueRead.SANDBOX_EXEC,), max_sandbox_steps=3)
        step_a = ReadIntent("a1", DialogueRead.SANDBOX_EXEC, '{"argv":["echo","wait"]}')
        provider2 = Mock()
        provider2.decide = AsyncMock(
            side_effect=[
                ReadDecision(step_a, ""),
                DialogueAnswer("Waiting for your approval."),
            ]
        )
        run_sandbox2 = AsyncMock(
            return_value=SandboxObservation(
                status="approval_required",
                execution_id="e-wait",
                request_id="req-123",
                output="Human approval required",
                retryable=False,
            ).to_dict()
        )
        answer2 = await turn_wait.run(
            provider2,
            read_memory=AsyncMock(),
            read_public_name=AsyncMock(),
            run_sandbox=run_sandbox2,
        )
        self.assertEqual(answer2, "Waiting for your approval.")
        self.assertEqual(
            [c.kwargs["allow_read"] for c in provider2.decide.await_args_list],
            [True, False],
        )


class TestGatewaySandboxBridgeLive(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="angela-p3-bridge-")
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir(mode=0o700)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _gateway(self, *, mode: str = "auto-review", reviewer=None) -> SandboxGateway:
        return SandboxGateway(
            self.home,
            runner=_make_live_runner(),
            approval_settings=OperatorApprovalSettings(mode),
            reviewer=reviewer or (lambda _p: ReviewVerdict("allowed", risk_level="low")),
        )

    async def test_bridge_typed_outcomes_and_injection_denial(self) -> None:
        gw = self._gateway(mode="auto-review")
        bridge = GatewaySandboxBridge(gw, task_id="task-p3", max_observation_tokens=160, max_turn_tokens=400)

        # 1. Model attempting to inject permission_profile or helper_path is denied immediately.
        injected = await bridge.execute_intent(
            {"argv": ["/bin/echo", "hi"], "permission_profile": {"type": "disabled"}}
        )
        self.assertEqual(injected["status"], "denied")
        self.assertEqual(injected["denial_reason"], "invalid_arguments")

        # 2. Permanent boundary (sudo / rm) is denied by Gateway.
        perm_denied = await bridge.execute_intent({"argv": ["sudo", "id"]})
        self.assertEqual(perm_denied["status"], "denied")
        self.assertEqual(perm_denied["denial_reason"], "privilege_elevation")

        # 3. Successful real sandbox run.
        ok = await bridge.execute_intent({"argv": ["/bin/echo", "hello-p3"], "execution_id": "exec-ok"})
        self.assertEqual(ok["status"], "ok")
        self.assertEqual(ok["exit_code"], 0)
        self.assertEqual(ok["output"].strip(), "hello-p3")
        self.assertFalse(ok["receipt_resolved"])

        # 4. Non-zero exit -> typed "failed" observation.
        failed = await bridge.execute_intent({"argv": ["/bin/sh", "-c", "echo err-msg >&2; exit 7"]})
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["exit_code"], 7)
        self.assertIn("err-msg", failed["output"])

        # 5. Timeout -> typed "timed_out" observation.
        timed = await bridge.execute_intent({"argv": ["/bin/sh", "-c", "sleep 10"], "timeout_seconds": 1})
        self.assertEqual(timed["status"], "timed_out")
        self.assertTrue(timed["timed_out"])
        self.assertEqual(timed["exit_code"], 124)

        # 6. Retry with already-finished execution_id resolves from TaskLedger receipt without re-running.
        replayed = await bridge.execute_intent({"argv": ["/bin/echo", "hello-p3"], "execution_id": "exec-ok"})
        self.assertEqual(replayed["status"], "ok")
        self.assertTrue(replayed["receipt_resolved"])
        self.assertEqual(replayed["output"].strip(), "hello-p3")

    async def test_bridge_resolves_interrupted_receipt_and_bounds_large_output(self) -> None:
        gw = self._gateway(mode="manual")
        bridge = GatewaySandboxBridge(gw, task_id="task-int", max_observation_tokens=150, max_turn_tokens=320)

        # Manual mode returns approval_required and records PendingSandboxApproval.
        pending = await bridge.execute_intent({"argv": ["/bin/echo", "wait"], "execution_id": "exec-pend"})
        self.assertEqual(pending["status"], "approval_required")
        self.assertEqual(len(bridge.pending_approvals), 1)
        self.assertEqual(bridge.pending_approvals[0].request_id, pending["request_id"])

        # Simulate crash during execution (state='started' in TaskLedger).
        with gw.ledger.locked("task-int") as db, transaction(db):
            db.execute("UPDATE sandbox_executions SET state='started' WHERE execution_id='exec-pend'")

        resolved = await bridge.execute_intent({"argv": ["/bin/echo", "wait"], "execution_id": "exec-pend"})
        self.assertEqual(resolved["status"], "interrupted")
        self.assertTrue(resolved["receipt_resolved"])
        self.assertFalse(resolved["retryable"])

        # Large real sandbox output is truncated to context token budget BEFORE entering model context.
        gw.set_approval_mode("full-access")
        noisy = await bridge.execute_intent(
            {
                "argv": [
                    "/usr/bin/python3",
                    "-c",
                    "print('HEAD_OK'); print('X' * 15000); print('TAIL_OK')",
                ]
            }
        )
        self.assertEqual(noisy["status"], "ok")
        self.assertTrue(noisy["output_truncated_for_context"])
        self.assertGreater(noisy["original_output_bytes"], 15000)
        self.assertLessEqual(estimate_tokens(noisy["output"]), 150)
        self.assertIn("HEAD_OK", noisy["output"])
        self.assertIn("TAIL_OK", noisy["output"])

        # Working memory digest is compact and strictly bounded.
        wm_note = bridge.working_memory_summary(max_tokens=120)
        self.assertIn("SANDBOX EXECUTION SUMMARY", wm_note)
        self.assertLessEqual(estimate_tokens(wm_note), 120)

    async def test_end_to_end_local_dialogue_provider_with_sandbox_bridge(self) -> None:
        gw = self._gateway(mode="auto-review")
        bridge = GatewaySandboxBridge(gw, task_id="task-wire", max_observation_tokens=200, max_turn_tokens=500)

        posted_requests: list[dict] = []

        def _handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            posted_requests.append(body)
            if len(posted_requests) == 1:
                return httpx.Response(
                    200,
                    json={
                        "model": "qwen4-local",
                        "choices": [
                            {
                                "finish_reason": "tool_calls",
                                "message": {
                                    "role": "assistant",
                                    "content": "",
                                    "tool_calls": [
                                        {
                                            "id": "call_sbx_1",
                                            "type": "function",
                                            "function": {
                                                "name": "run_sandbox_command",
                                                "arguments": json.dumps(
                                                    {
                                                        "argv": [
                                                            "/bin/sh",
                                                            "-c",
                                                            "printf 'computed=42' > result.txt && cat result.txt",
                                                        ]
                                                    }
                                                ),
                                            },
                                        }
                                    ],
                                },
                            }
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "model": "qwen4-local",
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "role": "assistant",
                                "content": "The sandbox command completed and produced computed=42.",
                            },
                        }
                    ],
                },
            )

        cfg = SimpleNamespace(
            provider="openai",
            base_url="http://127.0.0.1:8080/v1",
            api_key="",
            model_name="qwen4-local",
            temperature=0.2,
            max_tokens=256,
            timeout_seconds=30.0,
            with_options=lambda _opts: cfg,
        )
        engine = SimpleNamespace(configs=(cfg,), _local_model=None)
        observed_events: list[tuple[str, str]] = []

        answer, evidence = await generate_with_public_tool(
            engine,
            messages=[ChatTurn("user", "Run a quick workspace check.")],
            system_prompt="You are Angela.",
            source_text="Run a quick workspace check.",
            platform="desktop",
            public_enabled=False,
            sandbox_bridge=bridge,
            transport=httpx.MockTransport(_handler),
            on_observation=lambda name, status: observed_events.append((name, status)),
        )

        self.assertIsNone(evidence)
        self.assertIn("computed=42", str(answer))
        self.assertEqual(observed_events, [("run_sandbox_command", "ok")])
        self.assertEqual(len(posted_requests), 2)

        # Verify the second model request received the typed tool observation.
        second_messages = posted_requests[1]["messages"]
        tool_msg = next(m for m in second_messages if m.get("role") == "tool")
        self.assertEqual(tool_msg["tool_call_id"], "call_sbx_1")
        obs_json = json.loads(tool_msg["content"])
        self.assertEqual(obs_json["status"], "ok")
        self.assertEqual(obs_json["output"], "computed=42")
        self.assertEqual((gw.default_writable_root / "result.txt").read_text(encoding="utf-8"), "computed=42")


if __name__ == "__main__":
    unittest.main()
