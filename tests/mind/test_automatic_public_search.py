"""Regression coverage for bounded conversational public lookup."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx

from services.core.chatbot.web_terms import classify_chat_turn
from services.core.chatbot.web_answer import requested_search
from services.core.chatbot.web_search import search_public_term, search_web


class ConversationalSearchTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_general_routing_gets_single_focused_retry(self):
        engine = SimpleNamespace(generate_response=AsyncMock(side_effect=[
            "malformed", json.dumps({"terms": ["八目迷"]}, ensure_ascii=False)]))
        result = await classify_chat_turn("我最近在讀八目迷的小說", engine)
        self.assertEqual(result.terms, ("八目迷",))
        self.assertEqual(engine.generate_response.await_count, 2)
        self.assertEqual(engine.generate_response.await_args.kwargs["task_context"], "web:public-mentions")
        payload = json.loads(engine.generate_response.await_args.kwargs["messages"][0].content)
        self.assertEqual(payload["participant_names"], ["アンジェラ・バルザック"])

    async def test_unknown_published_author_gets_second_chance(self):
        engine = SimpleNamespace(generate_response=AsyncMock(side_effect=[
            '{"terms":[],"memory_scope":"none","social_plan":false}',
            '{"terms":["八目迷"]}']))
        needs = await classify_chat_turn("我正在看八目迷的小說", engine)
        self.assertEqual(needs.terms, ("八目迷",))
        self.assertEqual(needs.memory_scope, "none")
        self.assertFalse(needs.social_plan)

    async def test_private_and_opt_out_do_not_export_names(self):
        engine = SimpleNamespace(generate_response=AsyncMock(side_effect=[
            '{"terms":[],"memory_scope":"both","social_plan":true}',
            '{"terms":["小葉"]}']))
        needs = await classify_chat_turn("我朋友小葉寫了小說", engine)
        self.assertEqual(needs.terms, ())
        engine.generate_response.reset_mock()
        self.assertFalse((await classify_chat_turn("不要上網查八目迷的小說", engine)).terms)
        engine.generate_response.assert_not_awaited()

    async def test_local_qwen4_routing_disables_template_thinking(self):
        engine = SimpleNamespace(configs=[SimpleNamespace(
            model_name="qwen4-endogenous", base_url="http://127.0.0.1:8080/v1")],
            generate_response=AsyncMock(return_value=
            '{"terms":["八目迷"],"memory_scope":"none","social_plan":false}'))
        self.assertEqual((await classify_chat_turn("我在讀八目迷的小說", engine)).terms, ("八目迷",))
        options = engine.generate_response.await_args.kwargs["request_options"]
        self.assertFalse(options["enable_thinking"])
        self.assertEqual(options["extra_body"], {"chat_template_kwargs": {"enable_thinking": False}})

    async def test_no_extra_classifier_on_greeting_or_ordinary_valid_route(self):
        engine = SimpleNamespace(generate_response=AsyncMock(return_value=
            '{"terms":[],"memory_scope":"none","social_plan":false}'))
        self.assertEqual((await classify_chat_turn("早安", engine)).terms, ())
        engine.generate_response.assert_not_awaited()
        self.assertEqual((await classify_chat_turn("今天想吃點甜的", engine)).terms, ())
        engine.generate_response.assert_awaited_once()

    async def test_kanji_name_recovers_in_japanese_encyclopedia(self):
        seen = []
        def response(request):
            seen.append(request.url.host)
            if request.url.host == "html.duckduckgo.com":
                return httpx.Response(429)
            if request.url.host == "api.mwmbl.org":
                return httpx.Response(200, json={"results": []})
            if request.url.host == "zh.wikipedia.org":
                return httpx.Response(200, json={"query": {"pages": []}})
            if request.url.host == "ja.wikipedia.org":
                self.assertEqual(request.url.params["gsrsearch"], "八目迷")
                return httpx.Response(200, json={"query": {"pages": [{
                    "title": "八目迷", "extract": "八目迷は日本の小説家。",
                    "fullurl": "https://ja.wikipedia.org/wiki/%E5%85%AB%E7%9B%AE%E8%BF%B7",
                    "index": 1}]}})
            self.fail("Unapproved host")
        rows = await search_public_term("八目迷", transport=httpx.MockTransport(response))
        self.assertIn("小説家", rows[0].excerpt)
        self.assertEqual(seen, ["html.duckduckgo.com", "api.mwmbl.org", "zh.wikipedia.org", "ja.wikipedia.org"])
        seen.clear()
        rows = await search_web("八目迷", transport=httpx.MockTransport(response))
        self.assertIn("小説家", rows[0].excerpt)

    def test_explicit_japanese_web_request(self):
        self.assertEqual(requested_search("八目迷についてネットで調べて").query, "八目迷")
        self.assertEqual(requested_search("ネットで調べて：八目迷").language, "ja")
        self.assertIsNone(requested_search("私のメモを調べて"))

    async def test_ordinary_chat_uses_lookup_without_search_command(self):
        import asyncio
        from unittest.mock import Mock, patch
        from packages.protocol.contracts.identity import PlatformIdentity
        from packages.protocol.contracts.memory import RetrievedMemory
        from services.core.chatbot import public_lookup
        from services.core.chatbot.chat_service import ConversationCoordinator
        from services.core.chatbot.conversation import ConversationSessionBuffer
        from services.core.chatbot.llm.engine import GenerationText
        from services.core.chatbot.runtime import AdapterRuntime
        from services.core.chatbot.web_search import SearchResult

        memory = SimpleNamespace(backend_name="sennmem-dialog", storage_identity="offline",
            recorded_at=lambda: "2026-12-09T00:00:00+00:00",
            recall=AsyncMock(return_value=RetrievedMemory("", {})),
            commit_delivered_exchange=AsyncMock())
        writer = SimpleNamespace(generate_response=AsyncMock(
            return_value=GenerationText("八目迷は小説家なのね[1]。どの作品を読んでるの？", finish_reason="stop")))
        coordinator = ConversationCoordinator(chat_engine=writer, memory_system=memory,
            sessions=ConversationSessionBuffer(), system_prompt_factory=lambda _: "persona")
        classifier_engine = SimpleNamespace(generate_response=AsyncMock(side_effect=[
            "malformed", '{"terms":["八目迷"]}']))
        runtime = AdapterRuntime(memory=memory, journal=None, model_settings_store=None,
            coordinator=coordinator, vision_engine=Mock(), semaphore=asyncio.Semaphore(1),
            event_deduplicator=Mock(), web_term_engine=classifier_engine,
            turn_classifier=classify_chat_turn)
        search = AsyncMock(return_value=[SearchResult(
            "八目迷", "八目迷は日本の小説家。", "https://ja.wikipedia.org/wiki/Test")])
        sender = AsyncMock()
        with patch.object(public_lookup, "search_public_term", search):
            self.assertTrue(await runtime.process_message(
                identity=PlatformIdentity("telegram", "42"),
                text="我在讀八目迷的小說", send_text=sender))
        search.assert_awaited_once_with("八目迷")
        call = writer.generate_response.await_args.kwargs
        self.assertTrue(any("public_search\n" in msg.content for msg in call["messages"]))
        self.assertIn("八目迷", sender.await_args.args[0])
        self.assertNotIn("[1]", sender.await_args.args[0])
