import json
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx

from services.core.chatbot.llm.engine import LLMConfig, GenerationText
from services.core.chatbot.public_search_agent import generate_with_public_tool, native_supported, permitted_term
from services.core.chatbot.conversation import ChatTurn
from services.core.chatbot.web_search import SearchResult


def config():
    return LLMConfig(provider="openai", model_name="qwen4-endogenous", base_url="http://127.0.0.1:8080/v1",
                     api_key="local", timeout_seconds=10, max_tokens=512)


def model_response(content=None, calls=None):
    message = {"content": content}
    if calls is not None:
        message["tool_calls"] = calls
    return httpx.Response(200, json={"model": "qwen4-endogenous",
        "choices": [{"finish_reason": "tool_calls" if calls else "stop", "message": message}]})


def tool_call(term, name="search_public_name"):
    return {"id": "abc123", "type": "function",
            "function": {"name": name, "arguments": json.dumps({"term": term}, ensure_ascii=False)}}


class NativePublicToolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.engine = SimpleNamespace(configs=[config()])
        self.user = "我最近在讀八目迷的小說"
        self.observations = []
        self.search = AsyncMock(return_value=[SearchResult(
            "八目迷", "八目迷は日本の小説家。", "https://ja.wikipedia.org/wiki/Test")])

    async def run_model(self, handler, source=None):
        source = source or self.user
        return await generate_with_public_tool(self.engine,
            messages=[ChatTurn("user", "private earlier history"), ChatTurn("user", source)],
            system_prompt="Japanese persona", source_text=source, platform="telegram",
            search=self.search, transport=httpx.MockTransport(handler),
            on_observation=lambda name, status: self.observations.append((name, status)))

    async def test_native_action_observation_and_final_answer(self):
        seen = []
        def handle(req):
            packet = json.loads(req.content)
            seen.append(packet)
            self.assertEqual(req.url.host, "127.0.0.1")
            if len(seen) == 1:
                self.assertEqual(packet["tool_choice"], "auto")
                self.assertEqual(packet["tools"][0]["function"]["name"], "search_public_name")
                return model_response(calls=[tool_call("八目迷")])
            self.assertEqual(packet["tool_choice"], "auto")
            self.assertEqual(packet["messages"][-2]["tool_calls"][0]["id"], "abc123")
            observation = packet["messages"][-1]
            self.assertEqual(observation["role"], "tool")
            self.assertEqual(observation["tool_call_id"], "abc123")
            self.assertEqual(json.loads(observation["content"])["status"], "ok")
            return model_response("八目迷は小説家なのね[1]。どの作品？")
        answer, evidence = await self.run_model(handle)
        self.search.assert_awaited_once_with("八目迷")
        self.assertEqual(evidence.query, "八目迷")
        self.assertIn("小説家", answer)
        self.assertEqual(len(seen), 2)
        self.assertEqual(self.observations, [("search_public_name", "ok")])

    async def test_model_can_choose_direct_reply_without_search(self):
        answer, evidence = await self.run_model(lambda _: model_response("どんな小説なの？"))
        self.assertEqual(answer, "どんな小説なの？")
        self.assertIsNone(evidence)
        self.assertEqual(self.observations, [])
        self.search.assert_not_awaited()

    async def test_freeform_query_allowed_and_secret_or_control_rejected(self):
        # Cross-turn reference and multi-word plot query are now allowed without literal matching.
        for source, term in [("劇情故事你自己在網上查一下吧", "昨日の春に君を待つ あらすじ"),
                             (self.user, "八目迷 最新作品")]:
            self.assertTrue(permitted_term(term, source, "telegram"))
        # Malformed control chars and literal secret tokens are still denied.
        for source, term in [(self.user, "sk-1234567890abcdef"),
                             (self.user, "bad\nquery"),
                             (self.user, "   ")]:
            seen = []
            def handle(req):
                packet = json.loads(req.content)
                seen.append(packet)
                if len(seen) == 1:
                    return model_response(calls=[tool_call(term)])
                self.assertEqual(json.loads(packet["messages"][-1]["content"])["status"], "denied")
                return model_response("もう少し教えて。")
            _, evidence = await self.run_model(handle, source)
            self.assertIsNone(evidence)
        self.search.assert_not_awaited()

    async def test_native_search_returns_provider_title_without_literal_result_matching(self):
        source = "我現在看的是 昨日の春で 君を待つ"
        term = "昨日の春で 君を待つ"
        title = "きのうの春で、君を待つ"
        rows = [SearchResult(title, "八目迷の小説", "https://example.org/book")]
        responses = iter([model_response(calls=[tool_call(term)]), model_response("面白そうね。")])
        with patch("services.core.chatbot.public_search_agent.search_web", new=AsyncMock(return_value=rows)) as search:
            _, evidence = await generate_with_public_tool(self.engine,
                messages=[ChatTurn("user", source)], system_prompt="Japanese persona",
                source_text=source, platform="telegram", transport=httpx.MockTransport(lambda _: next(responses)))
        search.assert_awaited_once_with(term)
        self.assertEqual(evidence.results[0].title, title)

    async def test_unregistered_or_multiple_tools_cannot_execute(self):
        for calls in [[tool_call("八目迷", name="shell")], [tool_call("八目迷"), tool_call("八目迷")]]:
            with self.assertRaises(ValueError):
                await self.run_model(lambda _: model_response(calls=calls))
        self.search.assert_not_awaited()

    async def test_opt_out_and_remote_model(self):
        self.assertFalse(permitted_term("八目迷", "不要上網查八目迷", "telegram"))
        with self.assertRaises(ValueError):
            await self.run_model(lambda _: self.fail("must not contact model"), "不要上網查八目迷")
        self.assertFalse(native_supported(SimpleNamespace(configs=[config().model_copy(
            update={"base_url": "https://example.org/v1"})])))
        self.search.assert_not_awaited()

    async def test_up_to_two_searches_and_no_third_tool_call(self):
        call1 = {"id": "c1", "type": "function", "function": {"name": "search_public_name", "arguments": json.dumps({"term": "八目迷"}, ensure_ascii=False)}}
        call2 = {"id": "c2", "type": "function", "function": {"name": "search_public_name", "arguments": json.dumps({"term": "八目迷 あらすじ"}, ensure_ascii=False)}}
        call3 = {"id": "c3", "type": "function", "function": {"name": "search_public_name", "arguments": json.dumps({"term": "八目迷 感想"}, ensure_ascii=False)}}
        replies = iter([model_response(calls=[call1]),
                        model_response(calls=[call2]),
                        model_response(calls=[call3])])
        from services.core.chatbot.public_search_agent import PublicToolAnswerUnavailable
        with self.assertRaises(PublicToolAnswerUnavailable) as caught:
            await self.run_model(lambda _: next(replies))
        self.assertEqual(caught.exception.evidence.query, "八目迷 あらすじ")
        self.assertEqual(self.search.await_count, 2)

    async def test_writer_uses_native_tool_result_and_existing_review(self):
        from packages.protocol.contracts.identity import PlatformIdentity
        from packages.protocol.contracts.memory import RetrievedMemory
        from services.core.chatbot.chat_service import ConversationCoordinator
        from services.core.chatbot.conversation import ConversationSessionBuffer
        from services.core.chatbot.web_answer import WebEvidence
        from services.core.chatbot.web_terms import TurnNeeds

        self.engine.generate_response = AsyncMock(return_value=GenerationText("fallback", finish_reason="stop"))
        memory = SimpleNamespace(backend_name="sennmem-dialog", storage_identity="offline",
            recorded_at=lambda: "2026-12-09T00:00:00+00:00",
            recall=AsyncMock(return_value=RetrievedMemory("", {})), source_was_forgotten=lambda *_: False, commit_delivered_exchange=AsyncMock())
        coordinator = ConversationCoordinator(chat_engine=self.engine, memory_system=memory,
            sessions=ConversationSessionBuffer(), system_prompt_factory=lambda _: "persona")
        observation = WebEvidence("八目迷", tuple(await self.search("八目迷")), "ja", ("八目迷",))
        reply = GenerationText("八目迷は小説家なのね[1]。どの作品？", finish_reason="stop")
        with patch("services.core.chatbot.public_search_agent.generate_with_public_tool",
                   new=AsyncMock(return_value=(reply, observation))) as native:
            actual = await coordinator.handle(identity=PlatformIdentity("desktop", "local"),
                text=self.user, conversation_key="desktop:local:session:default", defer_commit=True,
                native_public_tool=True, turn_needs=TurnNeeds(memory_scope="none", social_plan=False))
            native.assert_awaited_once()
            self.engine.generate_response.assert_not_awaited()
            self.assertIn("八目迷", actual.text)
            self.assertNotIn("[1]", actual.text)
            self.assertEqual([row["phase"] for row in actual.generation_metadata["agent_turn_events"]],
                             ["admitted", "recalled", "prepared", "generated", "reviewed", "reply_ready"])

    async def test_runtime_does_not_preschedule_search_on_native_owner_turn(self):
        import asyncio
        from packages.protocol.contracts.identity import PlatformIdentity
        from packages.protocol.contracts.memory import RetrievedMemory
        from services.core.chatbot.character_life import CharacterLife
        from services.core.chatbot.chat_service import ConversationCoordinator
        from services.core.chatbot.conversation import ConversationSessionBuffer
        from services.core.chatbot.runtime import AdapterRuntime
        from services.core.chatbot.web_answer import WebEvidence
        from services.core.chatbot.web_terms import classify_chat_turn
        from services.core.chatbot import public_lookup

        self.engine.generate_response = AsyncMock(return_value=GenerationText("fallback", finish_reason="stop"))
        classifier = SimpleNamespace(generate_response=AsyncMock(return_value=
            '{"terms":["八目迷"],"memory_scope":"none","social_plan":false}'))
        memory = SimpleNamespace(backend_name="sennmem-dialog", storage_identity="offline",
            recorded_at=lambda: "2026-12-09T00:00:00+00:00",
            recall=AsyncMock(return_value=RetrievedMemory("", {})), source_was_forgotten=lambda *_: False, commit_delivered_exchange=AsyncMock())
        coordinator = ConversationCoordinator(chat_engine=self.engine, memory_system=memory,
            sessions=ConversationSessionBuffer(), system_prompt_factory=lambda _: "persona")
        runtime = AdapterRuntime(memory=memory, journal=None, model_settings_store=None,
            coordinator=coordinator, vision_engine=Mock(), semaphore=asyncio.Semaphore(1),
            event_deduplicator=Mock(), web_term_engine=classifier, turn_classifier=classify_chat_turn,
            character_life=CharacterLife(SimpleNamespace(mode="legacy", store=None)))
        observation = WebEvidence("八目迷", tuple(await self.search("八目迷")), "ja", ("八目迷",))
        answer = GenerationText("八目迷は小説家なのね[1]。どの作品？", finish_reason="stop")
        sink = AsyncMock()
        with patch.object(public_lookup, "search_public_term", AsyncMock()) as prescheduled, \
                patch("services.core.chatbot.public_search_agent.generate_with_public_tool",
                      new=AsyncMock(return_value=(answer, observation))) as native:
            self.assertTrue(await runtime.process_message(identity=PlatformIdentity("desktop", "local"),
                conversation_key="desktop:local:session:default", text=self.user, send_text=sink))
            native.assert_awaited_once()
            prescheduled.assert_not_awaited()
            self.assertIn("八目迷", sink.await_args.args[0])
        self.engine.generate_response.assert_not_awaited()
