import json
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch
import httpx

from packages.protocol.contracts.identity import PlatformIdentity
from packages.protocol.contracts.memory import RetrievedMemory
from services.core.chatbot.conversation import ChatTurn, ConversationSessionBuffer
from services.core.chatbot.chat_service import ConversationCoordinator
from services.core.chatbot.llm.engine import GenerationText
from services.core.chatbot.public_search_agent import generate_with_public_tool
from services.core.chatbot.web_terms import TurnNeeds
from tests.mind.test_native_public_tool import config, model_response, tool_call


def action(query, id="memory1"):
    return {"id": id, "type": "function",
            "function": {"name": "recall_personal_memory", "arguments": json.dumps({"query":query})}}


class NativeMemoryToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_model_can_reformulate_query_in_two_rounds(self):
        memory = AsyncMock(side_effect=[{"status":"empty"},{"status":"ok","evidence":"prior source"}])
        seen = []
        observations = []
        def handler(req):
            packet = json.loads(req.content)
            seen.append(packet)
            if len(seen) == 1:
                self.assertEqual({t["function"]["name"] for t in packet["tools"]},
                                 {"recall_personal_memory","search_public_name"})
                return model_response(calls=[action("first query")])
            self.assertEqual(packet["messages"][-1]["role"],"tool")
            self.assertEqual({t["function"]["name"] for t in packet["tools"]},
                             {"recall_personal_memory","search_public_name"})
            if len(seen) == 2:
                self.assertEqual(packet["tool_choice"], "auto")
                return model_response(calls=[action("second query","memory2")])
            self.assertEqual(packet["tool_choice"], "auto")
            return model_response("思い出したわ。")
        answer, web = await generate_with_public_tool(NS(configs=[config()]),
                messages=[ChatTurn("user","何をした？")],system_prompt="persona",
                source_text="何をした？",platform="telegram",memory_recall=memory,
                transport=httpx.MockTransport(handler),
                on_observation=lambda name, status: observations.append((name, status)))
        self.assertEqual(observations, [("recall_personal_memory", "empty"), ("recall_personal_memory", "ok")])
        self.assertEqual(answer,"思い出したわ。")
        self.assertIsNone(web)
        self.assertEqual([x.args[0] for x in memory.await_args_list],["first query","second query"])

    async def test_memory_recall_can_chain_into_public_search(self):
        from services.core.chatbot.web_search import SearchResult
        replies=iter([model_response(calls=[action("what book was mentioned")]),
                      model_response(calls=[tool_call("昨日の春に君を待つ あらすじ")]),
                      model_response("あらすじを確認したわ[1]。")])
        search=AsyncMock(return_value=[SearchResult("きのうの春で、君を待つ", "八目迷の小説。", "https://example.org/book")])
        answer, web = await generate_with_public_tool(NS(configs=[config()]),
            messages=[ChatTurn("user","劇情你自己查一下吧")],system_prompt="persona",
            source_text="劇情你自己查一下吧",platform="telegram",memory_recall=AsyncMock(return_value={"status":"ok"}),
            search=search,transport=httpx.MockTransport(lambda _:next(replies)))
        search.assert_awaited_once_with("昨日の春に君を待つ あらすじ")
        self.assertIsNotNone(web)
        self.assertIn("確認したわ", answer)

    async def test_runtime_writer_can_recall_when_classifier_skips_and_public_disabled(self):
        engine=NS(configs=[config()], generate_response=AsyncMock())
        memory=NS(backend_name="mem0",recall=AsyncMock(return_value=RetrievedMemory(
            "prior exhibition",{"events":[{"id":"source","original":"I visited an exhibition"}]})),
            recorded_at=lambda:"2026-12-09T00:00:00+00:00")
        life=NS(allows=lambda *_:True,writer_notes=lambda *_:(),writer_previous_speech=lambda *_:None,
                writer_self_state=lambda *_:{})
        host=ConversationCoordinator(chat_engine=engine,memory_system=memory,
                    sessions=ConversationSessionBuffer(),system_prompt_factory=lambda _: "persona")
        async def fake_native(engine, **opts):
            self.assertFalse(opts["public_enabled"])
            result=await opts["memory_recall"]("自分で決めた検索")
            self.assertEqual(result["status"],"ok")
            opts["on_observation"]("recall_personal_memory", result["status"])
            return GenerationText("展示を見に行ったんだね。",finish_reason="stop"),None
        with patch("services.core.chatbot.public_search_agent.generate_with_public_tool",side_effect=fake_native):
            reply=await host.handle(identity=PlatformIdentity("desktop","local"),
                conversation_key="desktop:local:session:default",text="何のため？",
                character_life=life,defer_commit=True,turn_needs=TurnNeeds(memory_scope="none",social_plan=False))
        self.assertEqual(reply.generation_metadata["native_memory_actions"],1)
        self.assertEqual(reply.generation_metadata["native_tool_observations"],
                         [{"name":"recall_personal_memory","status":"ok"}])
        self.assertEqual(reply.memory.raw_result["events"][0]["id"],"source")
        memory.recall.assert_awaited_once()
        self.assertEqual(memory.recall.call_args.kwargs["knowledge_bases"],())
        self.assertEqual(memory.recall.call_args.kwargs["session_id"],"desktop:local:session:default")

    async def test_owner_scope_and_remote_models_are_not_tool_eligible(self):
        from services.core.chatbot.native_memory_tool import eligible
        from packages.protocol.contracts.memory import MemoryRoute
        from packages.protocol.contracts.personal_owner import PersonalOwner
        owner=PersonalOwner("123")
        engine=NS(configs=[config()])
        host=NS(chat_engine=engine,memory_system=NS(backend_name="mem0"))
        request=NS(identity=PlatformIdentity("telegram","123"),session_key=owner.telegram_session,
                   character_life=owner,public_group_context="",voice_turn=False,web=None,
                   source_text="昨日のこと",text="昨日のこと",allowed_scopes=None)
        turn=NS(request=request,plan=NS(route=MemoryRoute(False,False,False,"casual")))
        writer=NS(engine=engine,mentioned=None)
        self.assertTrue(eligible(host,turn,writer))
        request.identity=PlatformIdentity("telegram","456")
        self.assertFalse(eligible(host,turn,writer))
        request.identity=PlatformIdentity("telegram","123")
        request.public_group_context="group"
        self.assertFalse(eligible(host,turn,writer))
        request.public_group_context=""
        request.source_text=request.text="不要查記憶"
        self.assertFalse(eligible(host,turn,writer))
        request.source_text=request.text="昨日のこと"
        host.chat_engine=NS(configs=[config().model_copy(update={"base_url":"https://example.org/v1"})])
        self.assertFalse(eligible(host,turn,writer))
