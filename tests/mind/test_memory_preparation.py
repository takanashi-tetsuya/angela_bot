import json
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from packages.protocol.contracts.identity import PlatformIdentity
from packages.protocol.contracts.memory import MemoryRoute, RetrievedMemory
from services.core.chatbot.conversation import ChatTurn
from services.core.chatbot.memory_preparation import parse_plan, prepare_personal_memory


class MemoryPreparationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.identity = PlatformIdentity("telegram", "123")
        self.request = NS(identity=self.identity, session_key="telegram:123:root:123",
                          voice_turn=False, web=None, public_group_context="",
                          character_life=NS(allows=lambda *_: True), allowed_scopes=None,
                          source_text="到了學校還是讀那本小說", text="到了學校還是讀那本小說")
        self.messages = [
            ChatTurn("user", "老師會管我", message_id="old"),
            ChatTurn("assistant", "老師知道你在讀小說嗎？", message_id="assistant"),
            ChatTurn("user", "老師不管我，因為我日語足夠好", message_id="correction"),
            ChatTurn("user", self.request.text, message_id="latest"),
        ]
        self.turn = NS(request=self.request, plan=NS(route=MemoryRoute(False, False, False, "casual")),
                       memory=RetrievedMemory("", {}), timings={}, messages=self.messages)
        self.engine = NS(configs=[NS(provider="openai", base_url="http://127.0.0.1:8080/v1")],
                         generate_response=AsyncMock(return_value='{"focus_ids":["correction"],"query":null}'))
        self.host = NS(chat_engine=self.engine, memory_system=NS(backend_name="mem0", recall=AsyncMock()),
                       memory_notes=NS(context=lambda: "consolidated notes"))
        self.options = {"system_prompt": "persona", "messages": list(self.messages)}

    async def prepare(self):
        await prepare_personal_memory(self.host, self.turn, self.engine, self.options, mentioned=None)

    async def test_recent_correction_selected_without_recall_or_rewrite(self):
        from services.core.chatbot.memory_notes import source_ids

        await self.prepare()
        self.host.memory_system.recall.assert_not_called()
        self.engine.generate_response.assert_awaited_once()
        supplied = self.options["messages"][-2].content
        self.assertIn("老師不管我", supplied)
        self.assertNotIn("老師會管我", supplied)
        self.assertEqual(self.options["messages"][-1], self.messages[-1])
        self.assertEqual(len(self.turn.messages), 4)
        packet = json.loads(self.engine.generate_response.call_args.kwargs["messages"][0].content)
        self.assertEqual(packet["notes"], "consolidated notes")
        self.assertEqual(packet["recent"][0]["recorded_at"], self.messages[0].history_timestamp)
        self.assertIn(self.messages[2].history_timestamp, supplied)
        self.assertEqual(source_ids(self.turn, "123"), ({"correction", "latest"}, {"correction", "latest"}))
        self.assertIn("check whether their earlier messages or memory already contain the answer",
                      self.engine.generate_response.call_args.kwargs["system_prompt"])

    async def test_query_reads_original_memory_and_preserves_provenance(self):
        self.engine.generate_response.return_value = '{"focus_ids":[],"query":"老師對我上課看小說的態度"}'
        result = RetrievedMemory("remembered", {"events": [{"id": "restart-record", "original": "老師不管我"}]})
        self.host.memory_system.recall.return_value = result
        await self.prepare()
        self.host.memory_system.recall.assert_awaited_once()
        self.assertEqual(self.host.memory_system.recall.call_args.args[0], self.identity)
        self.assertEqual(self.host.memory_system.recall.call_args.kwargs["knowledge_bases"], ())
        self.assertIn("restart-record", self.options["messages"][-2].content)
        self.assertTrue(self.turn.memory.raw_result["prospective_recall"])

    async def test_unknown_fact_preserved(self):
        self.engine.generate_response.return_value = '{"focus_ids":[],"query":"missing personal fact"}'
        self.host.memory_system.recall.return_value = RetrievedMemory("", {})
        await self.prepare()
        self.assertIn('"status": "empty"', self.options["messages"][-2].content)
        self.assertNotIn("prospective_recall", self.turn.memory.raw_result)

    async def test_invalid_plan_and_timeout_fall_back(self):
        self.engine.generate_response.return_value = 'not json?'
        await self.prepare()
        self.assertEqual(self.options["messages"], self.messages)
        self.host.memory_system.recall.assert_not_called()
        self.engine.generate_response.side_effect = TimeoutError()
        await self.prepare()
        self.assertEqual(self.options["messages"], self.messages)

    async def test_privacy_and_disable(self):
        for attr, value in [("public_group_context", "public"), ("allowed_scopes", ("x",)),
                            ("source_text", "不要查記憶")]:
            old = getattr(self.request, attr)
            setattr(self.request, attr, value)
            await self.prepare()
            setattr(self.request, attr, old)
        with patch.dict("os.environ", {"ANGELA_PROSPECTIVE_RECALL": "0"}):
            await self.prepare()
        self.engine.generate_response.assert_not_called()

    def test_only_actual_human_ids_allowed(self):
        self.assertEqual(parse_plan('{"focus_ids":["assistant","fake","old"],"query":null}', {"old"}), (["old"], None))
        self.assertEqual(parse_plan('{"focus_ids":[],"query":"x","command":"x"}', set()), ([], None))
