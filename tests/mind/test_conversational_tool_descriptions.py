import json
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock

import httpx

from services.core.chatbot.conversation import ChatTurn
from services.core.chatbot.memory_notes import MEMORY_NOTE_DELETE_TOOL, MEMORY_NOTE_TOOL
from services.core.chatbot.native_memory_tool import MEMORY_RECALL_TOOL
from services.core.chatbot.prompts.assembly import PromptAssembly, PromptTier
from services.core.chatbot.public_search_agent import generate_with_public_tool
from services.core.chatbot.tool_description import ToolDescription, TOOL_OBSERVATION_GUIDANCE
from services.core.chatbot.web_answer import PUBLIC_SEARCH_TOOL
from services.core.sandbox_dialogue_bridge import SANDBOX_EXEC_TOOL
from tests.mind.test_native_public_tool import config, model_response


class ToolDescriptionTests(unittest.TestCase):
    def test_existing_schema_explains_action_and_observation(self):
        for definition in (MEMORY_RECALL_TOOL, PUBLIC_SEARCH_TOOL, MEMORY_NOTE_TOOL, MEMORY_NOTE_DELETE_TOOL, SANDBOX_EXEC_TOOL):
            schema = definition.schema()
            with self.subTest(tool=schema["function"]["name"]):
                fn = schema["function"]
                for label in ("Purpose:", "Use when:", "Returns:", "Limits:"):
                    self.assertIn(label, fn["description"])
                properties = fn["parameters"]["properties"]
                expected = {SANDBOX_EXEC_TOOL.name: ["argv"], MEMORY_NOTE_TOOL.name: ["id", "revision", "kind", "content"]}
                self.assertEqual(fn["parameters"]["required"], expected.get(definition.name, list(properties)))
                self.assertFalse(fn["parameters"]["additionalProperties"])
                self.assertTrue(all(p.get("description") for p in properties.values()))

    def test_undocumented_parameter_rejected(self):
        spec = ToolDescription("purpose", "when", "output", "limits")
        with self.assertRaises(ValueError):
            spec.schema("example", {"value": {"type": "string"}})

    def test_named_sections_keep_turn_data_out_of_the_cached_prefix(self):
        sections = PromptAssembly()
        sections.add("identity", "persona")
        sections.add("clock", "current clock", tier=PromptTier.TURN)
        sections.add("rules", "follow the evidence")
        sections.add("rules", "follow the evidence")
        sections.add("shared_rules", "follow the evidence")
        self.assertEqual(sections.system_prompt(separate_turn=True), "persona\n\nfollow the evidence")
        self.assertEqual(sections.turn_context(), "current clock")
        self.assertEqual(sections.system_prompt(), "persona\n\nfollow the evidence\n\ncurrent clock")
        sections.add("time_hint", "time hint", tier=PromptTier.TURN, first=True)
        self.assertEqual(sections.turn_context(), "time hint\n\ncurrent clock")
        self.assertEqual(sections.system_prompt(separate_turn=True), "persona\n\nfollow the evidence")
        exported = sections.system_sections(separate_turn=True)
        self.assertEqual(exported.system_prompt(), "persona\n\nfollow the evidence")
        self.assertEqual(exported.turn_context(), "")
        with self.assertRaises(ValueError):
            sections.add("rules", "contradictory replacement")


class NativeToolPromptTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_admitted_tool_definitions_contribute_guidance_and_schema(self):
        definitions = (MEMORY_RECALL_TOOL, MEMORY_NOTE_TOOL, PUBLIC_SEARCH_TOOL, SANDBOX_EXEC_TOOL)
        unavailable_action = AsyncMock(side_effect=AssertionError("No tool should be invoked"))
        bridge = NS(gateway=NS(approval_mode="manual"), execute_intent=unavailable_action)

        async def capture(**kwargs):
            packets = []
            def respond(request):
                packets.append(json.loads(request.content))
                return model_response("了解。")
            await generate_with_public_tool(NS(configs=[config()]),
                messages=[ChatTurn("user", "Hello")], system_prompt="persona",
                source_text="Hello", platform="desktop",
                transport=httpx.MockTransport(respond), **kwargs)
            self.assertEqual(len(packets), 1)
            return packets[0]

        search = await capture(public_enabled=True)
        self.assertEqual(search["tools"], [PUBLIC_SEARCH_TOOL.schema()])
        system = search["messages"][0]["content"]
        self.assertEqual(system.count(TOOL_OBSERVATION_GUIDANCE), 1)
        self.assertNotIn(PUBLIC_SEARCH_TOOL.prompt_guidance, system)
        self.assertIn(PUBLIC_SEARCH_TOOL.prompt_guidance, search["tools"][0]["function"]["description"])
        for definition in definitions:
            if definition is PUBLIC_SEARCH_TOOL:
                continue
            self.assertNotIn(definition.prompt_guidance, system)
        self.assertNotIn("Current Gateway approval mode", system)
        supplied = PromptAssembly()
        supplied.add("persona", "persona")
        supplied.add("tool_observations", TOOL_OBSERVATION_GUIDANCE)
        # A production writer already owns this section. Native assembly adds
        # it idempotently, rather than appending text for a second copy.
        packets = []
        def respond(request):
            packets.append(json.loads(request.content))
            return model_response("了解。")
        await generate_with_public_tool(NS(configs=[config()]),
            messages=[ChatTurn("user", "Hello")], system_prompt=supplied.system_prompt(),
            source_text="Hello", platform="desktop", public_enabled=True, base_sections=supplied,
            transport=httpx.MockTransport(respond))
        self.assertEqual(packets[0]["messages"][0]["content"].count(TOOL_OBSERVATION_GUIDANCE), 1)

        all_tools = await capture(public_enabled=True, memory_recall=unavailable_action,
                                  memory_note_upsert=unavailable_action, sandbox_bridge=bridge)
        self.assertEqual(all_tools["tools"], [definition.schema() for definition in definitions])
        system = all_tools["messages"][0]["content"]
        self.assertEqual(system.count(TOOL_OBSERVATION_GUIDANCE), 1)
        for definition, schema in zip(definitions, all_tools["tools"]):
            self.assertNotIn(definition.prompt_guidance, system)
            self.assertIn(definition.prompt_guidance, schema["function"]["description"])
        self.assertNotIn("Current Gateway approval mode", system)
        self.assertIn("Current Gateway approval mode for this conversation: manual.",
                      all_tools["messages"][-2]["content"])
        bridge.gateway.approval_mode = "auto_review"
        changed = await capture(public_enabled=True, memory_recall=unavailable_action,
                                memory_note_upsert=unavailable_action, sandbox_bridge=bridge)
        self.assertEqual(changed["messages"][0]["content"], system)
        self.assertEqual(changed["tools"], all_tools["tools"])
        self.assertLess(list(all_tools).index("tools"), list(all_tools).index("messages"))
        self.assertIn("Current Gateway approval mode for this conversation: auto_review.",
                      changed["messages"][-2]["content"])
        self.assertEqual(changed["messages"][-1]["content"], "Hello")
        unavailable_action.assert_not_awaited()
