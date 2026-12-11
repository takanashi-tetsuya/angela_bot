"""End-to-end live chat integration tests for SandboxChatFlow, writer wiring, memory coexistence, and legacy diagnostic removal."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from packages.protocol.contracts.identity import PlatformIdentity
from packages.protocol.contracts.memory import RetrievedMemory
from packages.protocol.contracts.personal_owner import DESKTOP_SESSION
from services.core.chatbot.chat_service import ConversationCoordinator
from services.core.chatbot.conversation import ConversationSessionBuffer
from services.core.chatbot.delivery import DeliveryLedger
from services.core.chatbot.runtime import AdapterRuntime
from services.core.chatbot.sandbox_chat import SandboxChatFlow
from services.core.chatbot.web_terms import TurnNeeds
from services.tool_gateway.approval_policy import OperatorApprovalSettings
from services.tool_gateway.codex_sandbox import (
    DEFAULT_HELPER_PATH,
    HELPER_BASENAME,
    CodexSandboxConfig,
    CodexSandboxRunner,
    compute_file_sha256,
)
from services.tool_gateway.sandbox_gateway import SandboxGateway
from services.tool_gateway.server import GatewaySession
from tests.mind.test_native_public_tool import config, model_response

REPO_ROOT = Path(__file__).resolve().parents[2]


def _live_runner() -> CodexSandboxRunner:
    for candidate in (
        DEFAULT_HELPER_PATH,
        REPO_ROOT / "third_party/codex/codex-rs/target/release" / HELPER_BASENAME,
    ):
        if candidate.is_file() and not candidate.is_symlink() and os.access(candidate, os.X_OK):
            if shutil.which("bwrap") is None:
                break
            return CodexSandboxRunner(
                CodexSandboxConfig(
                    helper_path=candidate,
                    expected_sha256=compute_file_sha256(candidate),
                    require_root_helper=os.lstat(candidate).st_uid == 0,
                    default_timeout_seconds=10.0,
                )
            )
    raise unittest.SkipTest("codex-linux-sandbox or bwrap unavailable")


def _sandbox_tool_call(argv: list[str], call_id: str = "sbx_call_1") -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": "run_command",
            "arguments": json.dumps({"argv": argv}),
        },
    }


def _memory_tool_call(query: str, call_id: str = "mem_call_1") -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": "recall_memory",
            "arguments": json.dumps({"query": query}),
        },
    }


class TestWorkspaceChatWiring(unittest.IsolatedAsyncioTestCase):
    async def test_private_telegram_write_is_registered_and_requires_exact_owner_approval(self):
        from services.core.chatbot.web_search import SearchResult

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            owner = PlatformIdentity("telegram", "123")
            room = "telegram:123:root:123"
            gateway = GatewaySession(workspace=home / "tool_workspace", audit_path=home / "audit.jsonl", reviewer=lambda _: True)
            flow = SandboxChatFlow(home=home, workspace_gateway=gateway)
            self.addCleanup(flow.close)
            life = SimpleNamespace(allows=lambda who, where: who == owner and where == room,
                writer_notes=lambda *_: (), writer_previous_speech=lambda *_: None, writer_self_state=lambda *_: {})
            engine = SimpleNamespace(configs=[config()], generate_response=AsyncMock())
            memory = SimpleNamespace(backend_name="mem0", recall=AsyncMock(return_value=RetrievedMemory("")),
                                     recorded_at=lambda: "2026-12-11T00:00:00+00:00")
            host = ConversationCoordinator(chat_engine=engine, memory_system=memory,
                                           sessions=ConversationSessionBuffer(), system_prompt_factory=lambda _: "persona",
                                           sandbox_flow=flow)
            text = "Research memo\nhttps://example.org/unused-in-chat\n" + "findings\n" * 1024
            actions = (("search_web", {"term": "released film"}), ("write_file", {"path": "research.md", "content": text}), ("end_turn", {}))
            packets = []

            def respond(request):
                packet = json.loads(request.content)
                name, arguments = actions[len(packets)]
                packets.append(packet)
                return model_response(calls=[{"id": f"call{len(packets)}", "type": "function", "function": {
                    "name": name, "arguments": json.dumps(arguments)}}])

            async def run_inline(callback, *args, **kwargs):
                return callback(*args, **kwargs)

            client = httpx.AsyncClient
            with (
                patch.dict(os.environ, {"ANGELA_SANDBOX_SHELL": "0", "ANGELA_PROSPECTIVE_RECALL": "0",
                                       "ANGELA_TELEGRAM_MIND_USER_ID": "123", "TELEGRAM_WHITELIST_ENABLED": "1",
                                       "TELEGRAM_ALLOWED_USERS": "123"}),
                patch("services.core.chatbot.sandbox_chat.asyncio.to_thread", new=run_inline),
                patch("services.core.chatbot.public_search_agent.httpx.AsyncClient",
                      side_effect=lambda **opts: client(**dict(opts, transport=httpx.MockTransport(respond)))),
                patch("services.core.chatbot.public_search_agent.search_web", new=AsyncMock(return_value=[
                    SearchResult(title="Film", excerpt="Release information", url="https://example.org/film")])),
            ):
                reply = await host.handle(identity=owner, conversation_key=room, text="調查並把結果寫成 memo",
                    character_life=life, defer_commit=True, native_public_tool=True,
                    turn_needs=TurnNeeds(memory_scope="none", social_plan=False), send_interim=AsyncMock())
                self.assertIn("write_file", {tool["function"]["name"] for tool in packets[0]["tools"]})
                self.assertNotIn("run_command", {tool["function"]["name"] for tool in packets[0]["tools"]})
                self.assertEqual(json.loads(packets[2]["messages"][-1]["content"])["status"], "approval_required")
                self.assertIn(text.rstrip("\n"), reply.text)
                request_id = re.search(r"/sandbox_approve ([a-f0-9]{32})", reply.text).group(1)
                target = home / "tool_workspace" / "research.md"
                self.assertFalse(target.exists())
                blocked = await flow.reply(owner, f"/sandbox_approve {request_id}", "telegram:123:other:123")
                self.assertIn("only authorized", blocked)
                self.assertFalse(target.exists())
                receipt = await flow.reply(owner, f"/sandbox_approve {request_id}", room)
                self.assertIn("Workspace write status: ok", receipt)
                self.assertEqual(target.read_text(), text)
                self.assertIn("No matching", await flow.reply(owner, f"/sandbox_approve {request_id}", room))


class TestLiveSandboxChatWiring(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="angela-live-sbx-chat-")
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir(mode=0o700)
        self.owner = PlatformIdentity("desktop", "local")
        self.session = DESKTOP_SESSION
        self.gw = SandboxGateway(
            self.home,
            runner=_live_runner(),
            approval_settings=OperatorApprovalSettings("manual"),
        )
        self.sandbox_flow = SandboxChatFlow(home=self.home, gateway=self.gw)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _coordinator(self) -> ConversationCoordinator:
        engine = SimpleNamespace(configs=[config()], generate_response=AsyncMock())
        memory = SimpleNamespace(
            backend_name="mem0",
            recall=AsyncMock(
                return_value=RetrievedMemory(
                    "2026-12-08: user prefers Python 3.12",
                    {"events": [{"id": "m1", "recorded_at": "2026-12-08T10:00:00+09:00"}]},
                )
            ),
            recorded_at=lambda: "2026-12-09T12:00:00+09:00",
        )
        return ConversationCoordinator(
            chat_engine=engine,
            memory_system=memory,
            sessions=ConversationSessionBuffer(),
            system_prompt_factory=lambda _: "You are Angela.",
            sandbox_flow=self.sandbox_flow,
        )

    async def test_manual_mode_chat_proposes_then_sandbox_approve_executes_in_real_bwrap(self) -> None:
        host = self._coordinator()
        life = SimpleNamespace(
            allows=lambda *_: True,
            writer_notes=lambda *_: (),
            writer_previous_speech=lambda *_: None,
            writer_self_state=lambda *_: {},
        )
        seen_tools: list[set[str]] = []

        def _transport_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            seen_tools.append({t["function"]["name"] for t in body.get("tools", [])})
            if len(seen_tools) == 1:
                return model_response(calls=[_sandbox_tool_call(["/bin/sh", "-c", "printf 'live-ok' > hello.txt && cat hello.txt"])])
            return model_response("コマンドの実行承認をお願いね。")

        real_async_client = httpx.AsyncClient

        def _client_factory(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(_transport_handler)
            return real_async_client(*args, **kwargs)

        with (
            patch.dict(os.environ, {"ANGELA_SANDBOX_SHELL": "1", "ANGELA_NATIVE_MEMORY_TOOL": "1"}),
            patch("services.core.chatbot.writer.get_reply_language", return_value="ja"),
            patch("services.core.chatbot.review.get_reply_language", return_value="ja"),
            patch("services.core.chatbot.public_search_agent.httpx.AsyncClient", side_effect=_client_factory),
        ):
            reply = await host.handle(
                identity=self.owner,
                conversation_key=self.session,
                text="工作區に hello.txt を作って中身を見せて",
                character_life=life,
                defer_commit=True,
                turn_needs=TurnNeeds(memory_scope="none", social_plan=False),
            )

        # Model received BOTH recall_memory and run_command!
        self.assertIn("run_command", seen_tools[0])
        self.assertIn("recall_memory", seen_tools[0])
        self.assertEqual(reply.generation_metadata["native_sandbox_actions"], 1)
        self.assertIn("【サンドボックス実行の承認待ち】", reply.text)
        match = re.search(r"/sandbox_approve ([0-9a-f]{32})", reply.text)
        self.assertIsNotNone(match, reply.text)
        req_id = match.group(1)

        # Now user approves via AdapterRuntime.command_reply()!
        ledger = DeliveryLedger(self.home / "delivery.sqlite")
        try:
            runtime = AdapterRuntime(
                memory=host.memory_system,
                journal=None,
                model_settings_store=None,
                coordinator=host,
                vision_engine=None,
                semaphore=asyncio.Semaphore(1),
                event_deduplicator=None,
                delivery_ledger=ledger,
                sandbox_flow=self.sandbox_flow,
            )
            exec_reply = await runtime.command_reply(self.owner, f"/sandbox_approve {req_id}", conversation_key=self.session)
            self.assertIsNotNone(exec_reply)
            self.assertTrue(getattr(exec_reply, "narrated", False))
            self.assertIn("status: ok", exec_reply)
            self.assertIn("Command:", exec_reply)
            self.assertIn("live-ok", exec_reply)
            self.assertEqual((self.gw.default_writable_root / "hello.txt").read_text(encoding="utf-8"), "live-ok")

            # Legacy /diag gpu is NO LONGER recognized; natural GPU phrasing flows to the model!
            legacy_diag = await runtime.command_reply(self.owner, "/diag gpu", conversation_key=self.session)
            self.assertIn("未知命令", legacy_diag)
            legacy_phrase = await runtime.command_reply(self.owner, "幫我查看顯存", conversation_key=self.session)
            self.assertIsNone(legacy_phrase)
        finally:
            ledger.close()

    async def test_mode_switch_full_access_runs_inline_and_preserves_memory_and_permanent_denials(self) -> None:
        host = self._coordinator()
        life = SimpleNamespace(
            allows=lambda *_: True,
            writer_notes=lambda *_: (),
            writer_previous_speech=lambda *_: None,
            writer_self_state=lambda *_: {},
        )

        # Switch to full-access via /sandbox_mode
        mode_reply = await self.sandbox_flow.reply(self.owner, "/sandbox_mode full-access", self.session)
        self.assertIn("full_access", mode_reply)
        status_reply = await self.sandbox_flow.reply(self.owner, "/sandbox_status", self.session)
        self.assertIn("Approval mode: full_access", status_reply)
        self.assertIn("Helper verified: yes", status_reply)

        # Stranger / unauthorized Telegram user is denied sandbox controls.
        stranger = PlatformIdentity("telegram", "999999")
        denied_ctrl = await self.sandbox_flow.reply(stranger, "/sandbox_status", "telegram:999999:root:999999")
        self.assertIn("only authorized", denied_ctrl)

        # One turn: model calls recall_memory AND run_command (executes inline in full-access!).
        step = 0

        def _handler(request: httpx.Request) -> httpx.Response:
            nonlocal step
            step += 1
            body = json.loads(request.content.decode("utf-8"))
            if step == 1:
                return model_response(calls=[_memory_tool_call("python version preference")])
            if step == 2:
                return model_response(calls=[_sandbox_tool_call(["/bin/echo", "inline-sandbox-42"])])
            tool_obs = json.loads(body["messages"][-1]["content"])
            self.assertEqual(tool_obs["status"], "ok")
            self.assertEqual(tool_obs["output"].strip(), "inline-sandbox-42")
            return model_response("記憶とサンドボックスの結果を確認したわ。inline-sandbox-42 だったよ。")

        real_async_client = httpx.AsyncClient

        def _client_factory(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(_handler)
            return real_async_client(*args, **kwargs)

        with patch.dict(os.environ, {"ANGELA_SANDBOX_SHELL": "1", "ANGELA_NATIVE_MEMORY_TOOL": "1"}):
            with patch("services.core.chatbot.public_search_agent.httpx.AsyncClient", side_effect=_client_factory):
                reply = await host.handle(
                    identity=self.owner,
                    conversation_key=self.session,
                    text="記憶を確認してからコマンドを動かして",
                    character_life=life,
                    defer_commit=True,
                    turn_needs=TurnNeeds(memory_scope="none", social_plan=False),
                )

        self.assertIn("inline-sandbox-42", reply.text)
        self.assertEqual(reply.generation_metadata["native_memory_actions"], 1)
        self.assertEqual(reply.generation_metadata["native_sandbox_actions"], 1)
        self.assertNotIn("【サンドボックス実行の承認待ち】", reply.text)

    def test_system_prompt_describes_sandbox_and_not_removed_diagnostics(self) -> None:
        from services.core.chatbot.prompts.system_prompt_config import system_prompt_value
        from services.core.chatbot.tool_description import TOOL_OBSERVATION_GUIDANCE
        from services.core.sandbox_dialogue_bridge import SANDBOX_EXEC_TOOL

        rules = system_prompt_value("chat", "rules")
        self.assertNotIn("run_command", rules)
        self.assertIn("/sandbox_approve", TOOL_OBSERVATION_GUIDANCE)
        self.assertNotIn("/sandbox_approve", rules)
        self.assertEqual(SANDBOX_EXEC_TOOL.schema()["function"]["name"], "run_command")
        self.assertNotIn("GPU memory usage", rules)
        self.assertNotIn("Registered read-only operations are OS name", rules)
        self.assertNotIn("cannot run an arbitrary command", rules)

    async def test_single_tool_capable_pass_without_prospective_rewrite_and_logs_llm_transcript(self) -> None:
        from services.core.chatbot.trace.live import protect_character_request

        host = self._coordinator()
        life = SimpleNamespace(
            allows=lambda *_: True,
            writer_notes=lambda *_: ("internal-note",),
            writer_previous_speech=lambda *_: None,
            writer_self_state=lambda *_: {},
        )
        host.chat_engine.generate_response = AsyncMock(
            side_effect=AssertionError("outer tool-less rewrite must not run")
        )

        def _handler(request: httpx.Request) -> httpx.Response:
            return model_response("できるわよ。何か試してみたいコマンドはある？")

        real_async_client = httpx.AsyncClient

        def _client_factory(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(_handler)
            return real_async_client(*args, **kwargs)

        log_file = Path(self._tmp.name) / "logs" / "bot.log"
        with patch.dict(
            os.environ,
            {
                "ANGELA_SANDBOX_SHELL": "1",
                "ANGELA_NATIVE_MEMORY_TOOL": "1",
                "ANGELA_PROSPECTIVE_RECALL": "0",
                "ANGELA_LOG_ALL_LLM": "true",
                "LOG_FILE_PATH": str(log_file),
            },
        ), patch(
            "services.core.chatbot.public_search_agent.httpx.AsyncClient",
            side_effect=_client_factory,
        ):
            with protect_character_request(True):
                reply = await host.handle(
                    identity=self.owner,
                    conversation_key=self.session,
                    text="現在你能夠自主執行命令了嗎？",
                    character_life=life,
                    defer_commit=True,
                    turn_needs=TurnNeeds(memory_scope="none", social_plan=False),
                )

        self.assertEqual(reply.generation_metadata["producer_stage"], "writer_main")
        self.assertIn("できるわよ", reply.text)
        host.chat_engine.generate_response.assert_not_awaited()

        transcript_files = list((Path(self._tmp.name) / "logs" / "llm_transcripts").glob("*.jsonl"))
        self.assertEqual(len(transcript_files), 1)
        self.assertEqual(transcript_files[0].stat().st_mode & 0o777, 0o600)
        records = [json.loads(line) for line in transcript_files[0].read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertTrue(any(r["source"] == "local_dialogue_provider" and "run_command" in (r.get("tools") or []) for r in records))
        self.assertTrue(any("現在你能夠自主執行命令了嗎？" in json.dumps(r.get("messages"), ensure_ascii=False) for r in records))
        self.assertFalse(any("test-key" in line for line in transcript_files[0].read_text(encoding="utf-8").splitlines()))

    async def test_sandbox_approve_triggers_automatic_angela_followup(self) -> None:
        from services.core.sandbox_dialogue_bridge import PendingSandboxApproval
        from services.core.chatbot.runtime import AdapterRuntime

        host = self._coordinator()
        # Pre-register a pending manual approval via SandboxGateway.
        ev = self.gw.propose(
            self.sandbox_flow.task_id_for(self.owner, self.session),
            "exec-followup-1",
            ["/bin/echo", "followup-ok"],
        )
        req_id = str(ev["payload"]["request_id"])
        self.sandbox_flow.register_pending(
            self.owner,
            self.session,
            [
                PendingSandboxApproval(
                    task_id=self.sandbox_flow.task_id_for(self.owner, self.session),
                    execution_id="exec-followup-1",
                    request_id=req_id,
                    preview=dict(ev["payload"]),
                )
            ],
        )
        runtime = AdapterRuntime(
            memory=host.memory_system,
            journal=host.journal,
            model_settings_store=SimpleNamespace(),
            coordinator=host,
            vision_engine=SimpleNamespace(accepts_images=False),
            semaphore=asyncio.Semaphore(2),
            event_deduplicator=SimpleNamespace(),
            sandbox_flow=self.sandbox_flow,
        )
        sent: list[str] = []

        async def _send(text: str) -> None:
            sent.append(text)

        def _handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            self.assertIn("followup-ok", body["messages"][-1]["content"])
            return model_response("承認ありがとう！実行が完了して、出力は followup-ok だったわ。")

        real_async_client = httpx.AsyncClient

        def _client_factory(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(_handler)
            return real_async_client(*args, **kwargs)

        with patch.dict(os.environ, {"ANGELA_SANDBOX_SHELL": "1", "ANGELA_NATIVE_MEMORY_TOOL": "0"}), patch(
            "services.core.chatbot.public_search_agent.httpx.AsyncClient",
            side_effect=_client_factory,
        ):
            ok = await runtime.process_message(
                identity=self.owner,
                conversation_key=self.session,
                text=f"/sandbox_approve {req_id}",
                send_text=_send,
            )

        self.assertTrue(ok)
        self.assertEqual(len(sent), 2)
        self.assertIn("followup-ok", sent[0])
        self.assertIn("承認ありがとう", sent[1])

    async def test_background_mind_sandbox_execution_and_manual_approval_notice(self) -> None:
        from services.core.chatbot.telegram_life import TelegramCharacterLife
        from services.mind.model import NoteDraft, SandboxCommandDraft, ThoughtDraft
        from services.mind.runtime import MindRuntime
        from services.tool_gateway.approval_policy import ApprovalMode

        mind_dir = self.home / "mind_autonomy"
        mind_dir.mkdir(parents=True, exist_ok=True)
        now = [1_800_000_000.0]

        step_num = [0]

        async def _provider(data: dict) -> ThoughtDraft:
            self.assertIn("sandbox_workspace", data)
            step_num[0] += 1
            src_id = data["sources"][0]["id"]
            note_text = (
                "ワークスペースの中身を確認してみるわ。"
                if step_num[0] == 1
                else "今度は自律的に直接コマンドを実行して結果を確かめるわ。"
            )
            return ThoughtDraft(
                note=NoteDraft(
                    text=note_text,
                    links=[src_id],
                    kind="hypothesis",
                    audience="shareable",
                ),
                sandbox_command=SandboxCommandDraft(
                    argv=["/bin/echo", "bg-mind-ok"],
                    reason="ワークスペース状態を確認するため",
                    timeout_seconds=10.0,
                ),
                revisit_after=600.0,
            )

        mind = MindRuntime(
            mind_dir,
            owner="telegram:8840506375",
            provider=_provider,
            clock=lambda: now[0],
            min_interval=0.0,
        )
        self.assertTrue(await mind.start(background=False))
        try:
            mind.budget.set_settings("telegram:8840506375", enabled=True, silent=False, daily_llm_budget=60)
            life = TelegramCharacterLife(mind, "8840506375")
            with patch.dict(os.environ, {"ANGELA_SANDBOX_SHELL": "1", "ANGELA_TELEGRAM_MIND_USER_ID": "8840506375"}):
                life.attach_sandbox(self.sandbox_flow)

                # 1. Manual mode: queues approval notice & registers pending item for /sandbox_approve.
                self.gw.set_approval_mode(ApprovalMode.MANUAL)
                self.assertTrue(await mind.step())
                self.assertEqual(mind.last_outcome, "sandbox_proposed")
                sent_notices: list[str] = []

                async def _send_notice(_room, text: str) -> None:
                    sent_notices.append(text)

                room = SimpleNamespace(user_id=8840506375, thread_id=None, session=self.session)
                delivered = await life.deliver_sandbox_notice(
                    room,
                    can_send=lambda _: True,
                    busy=lambda _: False,
                    send=_send_notice,
                )
                self.assertTrue(delivered)
                self.assertEqual(len(sent_notices), 1)
                self.assertIn("/sandbox_approve", sent_notices[0])

                # 2. Full-access mode: executes directly in sandbox and records sandbox.result in mind.sqlite!
                self.gw.set_approval_mode(ApprovalMode.FULL_ACCESS)
                now[0] += 700.0
                self.assertTrue(await mind.step())
                events = mind.store.snapshot().events
                sbx_results = [e for e in events if e.producer == "sandbox.gateway" and e.kind == "sandbox.result"]
                self.assertTrue(sbx_results)
                self.assertIn("bg-mind-ok", sbx_results[-1].text)
        finally:
            await mind.close()

    async def test_sse_stream_reassembles_text_and_tool_calls_and_timeout_does_not_requeue(self) -> None:
        from services.core.chatbot.llm.sse import post_chat_completion

        sse_body = (
            'data: {"model":"qwen4-local","choices":[{"index":0,"finish_reason":null,"delta":{"role":"assistant","content":null}}]}\n\n'
            'data: {"model":"qwen4-local","choices":[{"index":0,"finish_reason":null,"delta":{"tool_calls":[{"index":0,"id":"call_1","type":"function","function":{"name":"run_sandbox_","arguments":"{\\"argv\\": [\\"/bin/echo\\","}}]}}]}\n\n'
            'data: {"model":"qwen4-local","choices":[{"index":0,"finish_reason":null,"delta":{"tool_calls":[{"index":0,"function":{"name":"command","arguments":" \\"hi\\"]}"}}]}}]}\n\n'
            'data: {"model":"qwen4-local","choices":[{"index":0,"finish_reason":"tool_calls","delta":{}}]}\n\n'
            'data: {"model":"qwen4-local","choices":[],"usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15}}\n\n'
            'data: [DONE]\n\n'
        ).encode("utf-8")

        def _sse_handler(request: httpx.Request) -> httpx.Response:
            sent_payload = json.loads(request.content.decode("utf-8"))
            self.assertTrue(sent_payload["stream"])
            return httpx.Response(200, content=sse_body, headers={"content-type": "text/event-stream"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(_sse_handler)) as client:
            collected = await post_chat_completion(
                client,
                "http://127.0.0.1:8080/v1/chat/completions",
                payload={"model": "qwen4-local", "messages": [{"role": "user", "content": "hi"}]},
                headers={},
            )
        choice = collected["choices"][0]
        self.assertEqual(choice["finish_reason"], "tool_calls")
        self.assertEqual(choice["message"]["tool_calls"][0]["id"], "call_1")
        self.assertEqual(choice["message"]["tool_calls"][0]["function"]["name"], "run_command")
        self.assertEqual(json.loads(choice["message"]["tool_calls"][0]["function"]["arguments"]), {"argv": ["/bin/echo", "hi"]})
        self.assertEqual(collected["usage"]["total_tokens"], 15)

        # Verify writer does NOT re-queue a duplicate chat_engine call when tool_writer times out.
        host = self._coordinator()
        host.chat_engine.generate_response = AsyncMock(
            side_effect=AssertionError("must not re-queue duplicate request after TimeoutError")
        )

        def _timeout_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("simulated single-slot timeout")

        real_async_client = httpx.AsyncClient

        def _client_factory(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(_timeout_handler)
            return real_async_client(*args, **kwargs)

        with patch.dict(os.environ, {"ANGELA_SANDBOX_SHELL": "1", "ANGELA_NATIVE_MEMORY_TOOL": "0"}), patch(
            "services.core.chatbot.public_search_agent.httpx.AsyncClient",
            side_effect=_client_factory,
        ):
            reply = await host.handle(
                identity=self.owner,
                conversation_key=self.session,
                text="ping",
                defer_commit=True,
                turn_needs=TurnNeeds(memory_scope="none", social_plan=False),
            )
        self.assertEqual(reply.generation_metadata["producer_stage"], "deadline_fallback")
        host.chat_engine.generate_response.assert_not_awaited()

    async def test_static_system_prompt_prefix_stays_identical_across_personal_turns(self) -> None:
        from packages.protocol.contracts.memory import RetrievedMemory

        host = self._coordinator()
        life = SimpleNamespace(
            allows=lambda *_: True,
            writer_notes=lambda *_: ("思考メモ",),
            writer_previous_speech=lambda *_: None,
            writer_self_state=lambda *_: {},
        )
        seen_system_prompts: list[str] = []
        seen_turn_contexts: list[str] = []

        def _handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            seen_system_prompts.append(body["messages"][0]["content"])
            seen_turn_contexts.append(next(row["content"] for row in body["messages"]
                                           if row["content"].startswith("TURN CONTEXT")))
            return model_response("了解したわ。")

        real_async_client = httpx.AsyncClient

        def _client_factory(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(_handler)
            return real_async_client(*args, **kwargs)

        clocks = iter(["CURRENT CLOCK: 2026-12-10T12:15+09:00", "CURRENT CLOCK: 2026-12-10T12:16+09:00"])
        memories = iter([
            RetrievedMemory("Memory batch A", {"events": [{"id": "e1", "text": "A"}]}, domains=("user",)),
            RetrievedMemory("Memory batch B", {"events": [{"id": "e2", "text": "B"}]}, domains=("user",)),
        ])
        host.memory_system.recall = AsyncMock(side_effect=lambda *a, **k: next(memories))

        with patch.dict(
            os.environ,
            {"ANGELA_SANDBOX_SHELL": "1", "ANGELA_NATIVE_MEMORY_TOOL": "1", "ANGELA_PROSPECTIVE_RECALL": "0"},
        ), patch(
            "services.core.chatbot.public_search_agent.httpx.AsyncClient",
            side_effect=_client_factory,
        ), patch(
            "services.core.chatbot.writer.clock_prompt",
            side_effect=lambda *_: next(clocks),
        ):
            for text in ("第一輪問題", "第二輪問題"):
                await host.handle(
                    identity=self.owner,
                    conversation_key=self.session,
                    text=text,
                    character_life=life,
                    defer_commit=True,
                    turn_needs=TurnNeeds(memory_scope="private", social_plan=False),
                )

        self.assertEqual(len(seen_system_prompts), 2)
        # System prompt prefix must be byte-for-byte identical across turns for KV-cache hits!
        self.assertEqual(seen_system_prompts[0], seen_system_prompts[1])
        self.assertNotIn("12:15", seen_system_prompts[0])
        self.assertNotIn("Memory batch A", seen_system_prompts[0])
        self.assertIn("12:15", seen_turn_contexts[0])
        self.assertIn('"id":"e1"', seen_turn_contexts[0])
        self.assertIn("12:16", seen_turn_contexts[1])
        self.assertIn('"id":"e2"', seen_turn_contexts[1])


if __name__ == "__main__":
    unittest.main()
