from __future__ import annotations

import asyncio
import os
from pathlib import Path
import tempfile
import unittest
import time
from unittest.mock import patch

from services.core.chatbot.chat_service import ConversationCoordinator
from services.core.chatbot.persona import apply_model_setting
from services.core.chatbot.llm.engine import (
    EngineFactory,
    GenerationOptions,
    LLMConfig,
    LLMEngine,
    Message,
)
from services.core.chatbot.llm.user_settings import UserModelSettingsStore
from services.core.chatbot.conversation import ConversationSessionBuffer
from packages.protocol.contracts.identity import PlatformIdentity
from packages.protocol.contracts.memory import DeadlineBudget, RetrievedMemory


class GenerationConfigurationTests(unittest.TestCase):
    @patch.dict(os.environ, {"MODEL_CONFIG_PATH": "config/openai_tiered.toml", "OPENAI_API_KEY": "offline-openai",
                             "SILICONFLOW_API_KEY": "offline-sf"})
    def test_official_route_orders_and_key_scope(self):
        full, mini, ds = "gpt-5.4", "gpt-5.4-mini", "deepseek-ai/DeepSeek-V3.2"
        for task, names in {"chat": [full, mini, ds], "vision": [full, mini], "embedding": ["Pro/BAAI/bge-m3"],
                            "chat_fast": [mini, ds], "extract": [mini, ds], "memory_intent": [mini, ds]}.items():
            with self.subTest(task=task):
                engine = EngineFactory.create(task)
                self.assertEqual([model.model_name for model in engine.configs], names)
                self.assertTrue(engine.async_http)
                for model in engine.configs:
                    if model.model_name.startswith("gpt"):
                        self.assertEqual((model.base_url, model.api_key), ("https://api.openai.com/v1", "offline-openai"))
                    else:
                        self.assertEqual((model.base_url, model.api_key), ("https://api.siliconflow.cn/v1", "offline-sf"))

    @patch.dict(os.environ, {"MODEL_CONFIG_PATH": "config/siliconflow_deepseek.toml",
                             "SILICONFLOW_API_KEY": "offline-fixture"})
    def test_siliconflow_profile_selects_one_provider_for_every_model_task(self):
        for task in ("chat", "chat_fast", "extract", "summary", "memory_intent", "memory_audit",
                     "memory_rewrite", "vision", "embedding"):
            with self.subTest(task=task):
                engine = EngineFactory.create(task)
                model, = engine.configs
                expected = "Pro/BAAI/bge-m3" if task == "embedding" else "deepseek-ai/DeepSeek-V3.2"
                self.assertEqual((model.provider, model.base_url, model.model_name, model.api_key),
                                 ("openai", "https://api.siliconflow.cn/v1", expected, "offline-fixture"))
                self.assertEqual(engine.max_retries, 1)
                self.assertTrue(model.require_response_model)
                self.assertFalse(engine.accepts_images)
                self.assertFalse(model.enable_thinking)
                if task != "embedding":
                    self.assertLessEqual(engine.request_deadline_seconds, 150)

    def test_pinned_text_model_refuses_other_response_models_and_image_requests(self):
        from unittest.mock import Mock
        model = LLMConfig(provider="openai", model_name="text-model", accepts_images=False,
                          require_response_model=True)
        engine = LLMEngine([model])
        response = Mock()
        response.json.return_value = {"model": "different", "choices": [{"message": {"content": "text"}}]}
        with patch("services.core.chatbot.llm.engine.httpx.post", return_value=response) as post:
            with self.assertRaisesRegex(ValueError, "configured model"):
                engine._call_openai(model, [Message(role="user", content="hello")])
            with self.assertRaisesRegex(ValueError, "text input only"):
                engine._call_openai(model, [Message(role="user", content=[{"type": "image_url"}])])
        post.assert_called_once()

    def test_live_main_reply_has_its_own_timeout_when_other_tasks_share_its_model(self):
        profile = Path(__file__).resolve().parents[2] / "services/core/chatbot/config/telegram_sol_low.toml"
        with patch.dict(os.environ, {"MODEL_CONFIG_PATH": str(profile), "OPENROUTER_API_KEY": "fixture"}), \
                patch("services.core.chatbot.llm.codex_cli.preflight", return_value="codex"):
            for task in ("chat", "chat_fast", "vision", "embedding"):
                with self.subTest(task=task):
                    engine = EngineFactory.create(task)
                    model, = engine.configs
                    self.assertEqual(model.timeout_seconds, 180 if task == "chat" else 90)
                    self.assertEqual(engine.max_retries, 1)
                    if task != "embedding":
                        self.assertEqual((model.provider, model.model_name, model.reasoning_effort),
                                         ("codex_cli", "gpt-6.2-sol", "low"))

    def test_per_call_options_override_without_mutating_base_config(self):
        base = LLMConfig(
            provider="openai",
            model_name="test",
            api_key="secret",
            enable_thinking=False,
            temperature=0.8,
            extra_body={"vendor_flag": "base"},
        )
        effective = base.with_options(
            {
                "enable_thinking": True,
                "thinking_budget": 2048,
                "temperature": 0.2,
                "extra_body": {"vendor_flag": "override"},
            }
        )
        self.assertFalse(base.enable_thinking)
        self.assertEqual(0.8, base.temperature)
        self.assertTrue(effective.enable_thinking)
        self.assertEqual(2048, effective.thinking_budget)
        self.assertEqual(0.2, effective.temperature)
        self.assertEqual("override", effective.extra_body["vendor_flag"])

    def test_explicit_auto_can_remove_a_model_thinking_default(self):
        base = LLMConfig(
            provider="openai",
            model_name="test",
            api_key="secret",
            enable_thinking=False,
        )
        effective = base.with_options(GenerationOptions(enable_thinking=None))
        self.assertIsNone(effective.enable_thinking)

    def test_factory_merges_global_task_and_model_layers(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "models.toml"
            config.write_text(
                """
[runtime]
max_retries = 2
retry_delay = 0.25
[defaults]
provider = "openai"
base_url = "https://example.invalid/v1"
api_key_env = "TEST_MODEL_KEY"
temperature = 0.7
max_tokens = 1000
[task_defaults.chat]
temperature = 0.3
max_tokens = 1200
[[engines.chat]]
model = "primary"
[[engines.chat]]
model = "fallback"
max_tokens = 600
enable_thinking = false
""".strip(),
                encoding="utf-8",
            )
            with patch.dict(
                os.environ,
                {
                    "MODEL_CONFIG_PATH": str(config),
                    "TEST_MODEL_KEY": "test-key",
                },
                clear=False,
            ):
                engine = EngineFactory.create("chat")
        self.assertEqual(2, engine.max_retries)
        self.assertEqual(0.25, engine.retry_delay)
        self.assertEqual(0.3, engine.configs[0].temperature)
        self.assertEqual(1200, engine.configs[0].max_tokens)
        self.assertEqual(600, engine.configs[1].max_tokens)
        self.assertFalse(engine.configs[1].enable_thinking)
        self.assertNotIn("api_key", str(engine.describe()))
        self.assertNotIn("test-key", str(engine.describe()))


class TraceConfigurationTests(unittest.TestCase):
    def test_content_switch_enables_request_and_response_without_summary_switch(self):
        from services.core.chatbot.llm import engine as engine_module

        config = LLMConfig(provider="openai", model_name="test", api_key="test-key")
        reply = unittest.mock.Mock()
        reply.json.return_value = {"choices": [{"message": {"content": "test-output"}}]}
        with patch.dict(os.environ, {
            "ENABLE_TRACE_LOGGING": "false",
            "ENABLE_TRACE_CONTENT_LOGGING": "true",
        }), patch.object(engine_module.httpx, "post", return_value=reply), patch.object(
            engine_module.logger, "info"
        ) as logged:
            result = LLMEngine([config])._call_openai(
                config, [Message(role="user", content="test-input")]
            )
        self.assertEqual(result, "test-output")
        lines = " ".join(str(call) for call in logged.call_args_list)
        self.assertIn("test-input", lines)
        self.assertIn("test-output", lines)
        self.assertNotIn("test-key", lines)

    def test_content_trace_overrides_warning_level_and_uses_private_file(self):
        import logging
        from uuid import uuid4
        from services.core.chatbot.utils.logger import setup_logger

        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
            "LOG_LEVEL": "WARNING",
            "LOG_FILE_PATH": str(Path(directory) / "bot.log"),
            "ENABLE_TRACE_LOGGING": "false",
            "ENABLE_TRACE_CONTENT_LOGGING": "true",
        }):
            trace_logger = setup_logger(f"test.trace.{uuid4().hex}")
            try:
                self.assertEqual(trace_logger.level, logging.INFO)
                trace_logger.info("[TRACE-CONTENT] test-model-content")
                for handler in trace_logger.handlers:
                    handler.flush()
                files = list(Path(directory).glob("*.log"))
                self.assertEqual(len(files), 1)
                self.assertEqual(files[0].stat().st_mode & 0o777, 0o600)
                self.assertIn("test-model-content", files[0].read_text(encoding="utf-8"))
            finally:
                for handler in trace_logger.handlers[:]:
                    trace_logger.removeHandler(handler)
                    handler.close()

    def test_summary_switch_does_not_log_content(self):
        from services.core.chatbot.llm import engine as engine_module

        config = LLMConfig(provider="openai", model_name="test", api_key="test-key")
        reply = unittest.mock.Mock()
        reply.json.return_value = {"choices": [{"message": {"content": "test-output"}}]}
        with patch.dict(os.environ, {
            "ENABLE_TRACE_LOGGING": "true",
            "ENABLE_TRACE_CONTENT_LOGGING": "false",
        }), patch.object(engine_module.httpx, "post", return_value=reply), patch.object(
            engine_module.logger, "info"
        ) as logged:
            LLMEngine([config])._call_openai(
                config, [Message(role="user", content="test-input")]
            )
        lines = " ".join(str(call) for call in logged.call_args_list)
        self.assertIn("[TRACE] OpenAI request", lines)
        self.assertNotIn("test-input", lines)
        self.assertNotIn("test-output", lines)


class RequestDeadlineTests(unittest.IsolatedAsyncioTestCase):
    @patch.dict(os.environ, {"MODEL_CONFIG_PATH": "config/openai_tiered.toml", "OPENAI_API_KEY": "fixture-oai",
                             "SILICONFLOW_API_KEY": "fixture-sf"})
    async def test_official_wire_and_siliconflow_fallback_keep_provider_format_and_key(self):
        import httpx
        calls = []
        client_cls = httpx.AsyncClient
        def receive(req):
            import json
            body = json.loads(req.content)
            calls.append(body["model"])
            if req.url.host == "api.openai.com":
                self.assertEqual(req.headers["authorization"], "Bearer fixture-oai")
                self.assertEqual(body["max_completion_tokens"], 100)
                self.assertEqual(body["reasoning_effort"], "none")
                self.assertFalse({"max_tokens", "enable_thinking"} & body.keys())
                return httpx.Response(429, json={"error": {"code": "insufficient_quota"}})
            self.assertEqual(req.url.host, "api.siliconflow.cn")
            self.assertEqual(req.headers["authorization"], "Bearer fixture-sf")
            self.assertEqual(body["max_tokens"], 100)
            self.assertFalse(body["enable_thinking"])
            self.assertFalse({"max_completion_tokens", "reasoning_effort"} & body.keys())
            return httpx.Response(200, json={"model": body["model"], "choices": [
                {"message": {"content": "delivered"}, "finish_reason": "stop"}]})
        def make_client(**options):
            return client_cls(transport=httpx.MockTransport(receive), **options)
        with patch("services.core.chatbot.llm.engine.httpx.AsyncClient", side_effect=make_client):
            r = await EngineFactory.create("chat").generate_response(
                [Message(role="user", content="hi")], request_options={"max_tokens": 100})
        self.assertEqual(str(r), "delivered")
        self.assertEqual(calls, ["gpt-5.4", "gpt-5.4-mini", "deepseek-ai/DeepSeek-V3.2"])

    async def test_slow_primary_is_cancelled_with_time_left_for_the_next_provider(self):
        attempts = []
        cancelled = asyncio.Event()
        configs = [LLMConfig(provider="openai", model_name=name, timeout_seconds=5.0) for name in ("slow", "fast")]
        engine = LLMEngine(configs, async_http=True, max_retries=1, request_deadline_seconds=.25)
        async def complete(config, *_):
            attempts.append(config.model_name)
            if config.model_name == "slow":
                try:
                    await asyncio.sleep(2)
                finally:
                    cancelled.set()
            return "ok"
        with patch.object(engine, "_call_http_async", side_effect=complete):
            reply = await engine.generate_response([Message(role="user", content="hi")])
        self.assertEqual(reply, "ok")
        self.assertTrue(cancelled.is_set())
        self.assertEqual(attempts, ["slow", "fast"])

    async def test_explicit_provider_refusal_does_not_retry_another_model(self):
        from unittest.mock import Mock
        from services.core.chatbot.llm.engine import ModelReplyRejected
        configs = [LLMConfig(provider="openai", model_name=name, require_response_model=True)
                   for name in ("primary", "alternate")]
        engine = LLMEngine(configs)
        response = Mock()
        response.json.return_value = {"model": "primary", "choices": [
            {"message": {"refusal": "refused", "content": ""}, "finish_reason": "stop"}]}
        with patch("services.core.chatbot.llm.engine.httpx.post", return_value=response) as post:
            with self.assertRaises(ModelReplyRejected):
                await engine.generate_response([Message(role="user", content="hi")])
        post.assert_called_once()

    async def test_exhausted_http_read_timeout_is_identifiable_to_the_writer(self):
        import httpx
        from services.core.chatbot.llm.engine import ModelRequestTimeout
        engine = LLMEngine([LLMConfig(provider="openai", model_name="one")], max_retries=1)
        with patch.object(engine, "_call_openai", side_effect=httpx.ReadTimeout("late")):
            with self.assertRaises(ModelRequestTimeout):
                await engine.generate_response([Message(role="user", content="hi")])

    @patch.dict(os.environ, {"MODEL_CONFIG_PATH": "config/model_config.example.toml",
                             "SILICONFLOW_API_KEY": "offline-example"})
    def test_foreground_models_have_no_deadline_or_http_timeout(self):
        for task in (
            "memory_intent", "memory_audit", "memory_rewrite", "chat", "chat_fast"
        ):
            with self.subTest(task=task):
                engine = EngineFactory.create(task)
                self.assertIsNone(engine.request_deadline_seconds)
                self.assertTrue(engine.configs)
                self.assertTrue(all(config.timeout_seconds is None for config in engine.configs))
        self.assertEqual(2, EngineFactory.create("chat").max_retries)

    async def test_transport_read_timeout_starts_real_second_request(self):
        import httpx
        from services.core.chatbot.llm import engine as engine_module

        engine = LLMEngine(
            [LLMConfig(provider="openai", model_name="primary", api_key="test",
                       timeout_seconds=None)],
            max_retries=2, retry_delay=0, request_deadline_seconds=None,
        )
        calls = []

        def provider(config, *_args):
            calls.append(config.model_name)
            if len(calls) == 1:
                raise httpx.ReadTimeout("offline transport failure")
            return "recovered"

        engine._call_openai = provider
        with patch.object(engine_module, "trace_emit") as emitted:
            answer = await engine.generate_response([Message(role="user", content="hi")])
        self.assertEqual("recovered", answer)
        self.assertEqual(["primary", "primary"], calls)
        self.assertTrue(any(
            call.args[0] == "route" and call.args[1] == "重試同一模型"
            for call in emitted.call_args_list
        ))

    async def test_engine_enforces_one_deadline_across_provider_attempts(self):
        engine = LLMEngine(
            [
                LLMConfig(
                    provider="openai",
                    model_name="slow",
                    api_key="test",
                )
            ],
            max_retries=1,
            request_deadline_seconds=0.03,
        )

        def slow(*_args, **_kwargs):
            time.sleep(1.0)
            return "late"

        engine._call_openai = slow
        with self.assertRaises(RuntimeError) as raised:
            await engine.generate_response([Message(role="user", content="hi")])
        from services.core.chatbot.llm.engine import ModelRequestTimeout
        self.assertIsInstance(raised.exception, ModelRequestTimeout)
        self.assertIn("task deadline exceeded", str(raised.exception))

    async def test_external_cancellation_observes_late_http_failure(self):
        import gc
        from threading import Event
        import httpx

        engine = LLMEngine(
            [LLMConfig(provider="openai", model_name="late", api_key="test")],
            max_retries=1,
            request_deadline_seconds=10.0,
        )
        started = Event()
        release = Event()
        finished = Event()

        def late_failure(*_args, **_kwargs):
            started.set()
            try:
                release.wait(timeout=1.0)
                raise httpx.ReadTimeout("late provider timeout")
            finally:
                finished.set()

        engine._call_openai = late_failure
        loop = asyncio.get_running_loop()
        unhandled = []
        previous_handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, context: unhandled.append(context))
        try:
            task = asyncio.create_task(
                engine.generate_response([Message(role="user", content="hi")])
            )
            self.assertTrue(await asyncio.to_thread(started.wait, 1.0))
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            release.set()
            self.assertTrue(await asyncio.to_thread(finished.wait, 1.0))
            gc.collect()
            await asyncio.sleep(0.01)
            self.assertEqual([], unhandled)
        finally:
            release.set()
            loop.set_exception_handler(previous_handler)

    async def test_deadline_does_not_wait_for_cancellation_resistant_sdk(self):
        engine = LLMEngine(
            [
                LLMConfig(
                    provider="openai",
                    model_name="stuck",
                    api_key="test",
                )
            ],
            max_retries=1,
            request_deadline_seconds=0.03,
        )
        from threading import Event

        release = Event()

        def cancellation_resistant(*_args, **_kwargs):
            release.wait(timeout=1.0)
            return "late"

        engine._call_openai = cancellation_resistant
        loop = asyncio.get_running_loop()
        started = loop.time()
        with self.assertRaises(RuntimeError):
            await engine.generate_response([Message(role="user", content="hi")])
        self.assertLess(loop.time() - started, 0.2)
        release.set()


class UserSettingsTests(unittest.TestCase):
    def test_settings_are_persistent_and_isolated_by_platform_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            first = UserModelSettingsStore(path)
            telegram_a = PlatformIdentity("telegram", "1001", "Teacher")
            telegram_b = PlatformIdentity("telegram", "1002", "Teacher")
            discord_a = PlatformIdentity("discord", "1001", "Teacher")
            first.update(
                telegram_a,
                thinking="on",
                thinking_budget=1536,
                temperature=0.4,
            )

            restored = UserModelSettingsStore(path)
            self.assertEqual("on", restored.get(telegram_a).thinking)
            self.assertEqual(1536, restored.get(telegram_a).thinking_budget)
            self.assertEqual("inherit", restored.get(telegram_b).thinking)
            self.assertEqual("inherit", restored.get(discord_a).thinking)

    def test_model_command_updates_only_current_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            store = UserModelSettingsStore(Path(directory) / "settings.json")
            first = PlatformIdentity("telegram", "1")
            second = PlatformIdentity("telegram", "2")
            response = apply_model_setting(store, first, ["thinking", "on"])
            self.assertIn("设置已保存", response)
            self.assertTrue(store.request_options(first)["enable_thinking"])
            self.assertEqual({}, store.request_options(second))
            apply_model_setting(store, first, ["reset"])
            self.assertEqual({}, store.request_options(first))


class CoordinatorGenerationOptionsTests(unittest.IsolatedAsyncioTestCase):
    async def test_coordinator_passes_identity_specific_chat_options(self):
        class EmptyMemory:
            async def recall(self, identity, question, route=None):
                return RetrievedMemory("")

        class CapturingChat:
            async def generate_response(
                self,
                messages,
                system_prompt,
                task_context="",
                request_options=None,
            ):
                self.task_context = task_context
                self.request_options = request_options
                return "reply"

        chat = CapturingChat()
        identity = PlatformIdentity("matrix", "stable-7")
        coordinator = ConversationCoordinator(
            chat_engine=chat,
            memory_system=EmptyMemory(),
            system_prompt_factory=lambda context: context,
            sessions=ConversationSessionBuffer(),
            generation_options_factory=lambda current: {
                "enable_thinking": current.key == identity.key,
                "temperature": 0.4,
            },
        )
        await coordinator.handle(identity=identity, text="你好")
        self.assertEqual("matrix:stable-7:chat", chat.task_context)
        self.assertEqual(
            {"enable_thinking": True, "temperature": 0.4},
            chat.request_options,
        )


if __name__ == "__main__":
    unittest.main()


def test_sol_writer_uses_supported_controls_and_checks_returned_model():
    from unittest.mock import Mock
    import pytest
    from services.core.chatbot.llm import engine
    from services.core.chatbot.llm.openrouter import SOL_MODEL

    config = engine.LLMConfig(provider="openai", model_name=SOL_MODEL, api_key="fixture",
                              top_p=1.0, extra_body={"reasoning": {"effort": "low"}})
    provider = Mock()
    provider.json.return_value = {"model": SOL_MODEL, "choices": [{"message": {"content": "answer"}}]}
    instance = engine.LLMEngine([config])
    with patch.object(engine.httpx, "post", return_value=provider) as post:
        assert instance._call_openai(config, [engine.Message(role="user", content="hello")]) == "answer"
        wire = post.call_args.kwargs["json"]
        assert wire["reasoning"] == {"effort": "low"} and wire["provider"]["require_parameters"]
        assert not {"temperature", "top_p"} & wire.keys()
        provider.json.return_value["model"] = "other-model"
        with pytest.raises(ValueError, match="different model"):
            instance._call_openai(config, [engine.Message(role="user", content="hello")])
