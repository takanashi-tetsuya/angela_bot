import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from packages.protocol.contracts.memory import MemoryRoute, RetrievedMemory
from packages.protocol.contracts.identity import PlatformIdentity
from services.core.chatbot.llm.engine import GenerationText
from services.core.chatbot.prospective_recall import recall_for_draft


class ProspectiveRecallTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.identity = PlatformIdentity("telegram", "123")
        self.request = NS(identity=self.identity, session_key="telegram:123:root:123",
                          voice_turn=False, web=None, public_group_context="",
                          character_life=NS(allows=lambda *_: True), allowed_scopes=None,
                          source_text="今天去博物館了", text="今天去博物館了")
        self.turn = NS(request=self.request, plan=NS(route=MemoryRoute(False, False, False, "casual")),
                       memory=RetrievedMemory("", {}), timings={})
        self.engine = NS(configs=[NS(provider="openai", base_url="http://127.0.0.1:8080/v1")])
        self.writer = NS(engine=self.engine, mentioned=None)
        self.records = [{"id": "old", "original": "我去博物館是為了看天文展"}]
        self.host = NS(memory_system=NS(backend_name="mem0", recall=AsyncMock(
            return_value=RetrievedMemory("museum exhibition reason", {"events": self.records}, domains=("private",)))))
        self.draft = GenerationText("博物館に行く理由は何なの？", finish_reason="stop")

    async def test_recall_from_intended_question_even_when_input_route_skipped(self):
        merged, context = await recall_for_draft(self.host, self.turn, self.writer, self.draft)
        self.assertEqual(context, "museum exhibition reason")
        self.assertEqual(merged.raw_result["events"], self.records)
        args, kwargs = self.host.memory_system.recall.call_args
        self.assertEqual(args[0], self.identity)
        self.assertIn("理由", args[1])
        self.assertEqual(kwargs["session_id"], self.request.session_key)
        self.assertTrue(kwargs["route"].user)
        self.assertFalse(kwargs["route"].knowledge)
        self.assertEqual(kwargs["knowledge_bases"], ())
        self.assertEqual(self.turn.memory.context, "")

    async def test_no_new_sources_no_rewrite(self):
        self.turn.memory.raw_result["events"] = self.records
        self.assertIsNone(await recall_for_draft(self.host, self.turn, self.writer, self.draft))

    async def test_no_question_no_recall(self):
        self.assertIsNone(await recall_for_draft(self.host, self.turn, self.writer,
                          GenerationText("そうなんだ。", finish_reason="stop")))
        self.host.memory_system.recall.assert_not_called()

    async def test_group_and_external_writer_no_private_recall(self):
        self.request.public_group_context = "group"
        self.assertIsNone(await recall_for_draft(self.host, self.turn, self.writer, self.draft))
        self.request.public_group_context = ""
        self.engine.configs[0].base_url = "https://example.com/v1"
        self.assertIsNone(await recall_for_draft(self.host, self.turn, self.writer, self.draft))
        self.host.memory_system.recall.assert_not_called()

    async def test_unavailable_memory(self):
        self.host.memory_system.recall.side_effect = TimeoutError()
        self.assertIsNone(await recall_for_draft(self.host, self.turn, self.writer, self.draft))

    async def test_writer_rewrites_before_delivery_using_source_records(self):
        from services.core.chatbot.writer import generate_reply
        from services.core.chatbot.conversation import ChatTurn
        self.request.native_public_tool = False
        self.writer.options = {"messages": [ChatTurn("user", self.request.text)], "system_prompt": "persona"}
        self.writer.stage = "writer_main"
        self.engine.generate_response = AsyncMock(side_effect=[
            self.draft, GenerationText("天文展を見に行ったんだね。", finish_reason="stop")])
        self.host.final_answer_gate = None
        answer, metadata = await generate_reply(self.host, self.turn, self.writer, NS(metadata={}))
        self.assertEqual(answer, "天文展を見に行ったんだね。")
        self.assertEqual(metadata["producer_stage"], "writer_prospective_recall")
        self.assertEqual(self.engine.generate_response.await_count, 2)
        self.assertIn("museum exhibition reason", self.engine.generate_response.call_args.kwargs["system_prompt"])
        self.assertIn("latest explicit user correction", self.engine.generate_response.call_args.kwargs["system_prompt"])
        self.assertEqual(self.turn.memory.raw_result["events"], self.records)

    async def test_access_timestamp_is_not_new_evidence(self):
        self.turn.memory.raw_result["events"] = [{**self.records[0], "recalled_at": "old"}]
        self.host.memory_system.recall.return_value.raw_result["events"] = [
            {**self.records[0], "recalled_at": "new", "previous_recalled_at": "old"}]
        self.assertIsNone(await recall_for_draft(self.host, self.turn, self.writer, self.draft))
