import unittest

from services.core.chatbot.memory_notes import NOTE_SCHEMA
from services.core.chatbot.public_search_agent import _MEMORY_SCHEMA, _TOOL_SCHEMA
from services.core.chatbot.tool_description import ToolDescription


class ToolDescriptionTests(unittest.TestCase):
    def test_existing_schema_explains_action_and_observation(self):
        for schema in (_MEMORY_SCHEMA, _TOOL_SCHEMA, NOTE_SCHEMA):
            with self.subTest(tool=schema["function"]["name"]):
                fn = schema["function"]
                for label in ("Purpose:", "Use when:", "Returns:", "Limits:"):
                    self.assertIn(label, fn["description"])
                properties = fn["parameters"]["properties"]
                self.assertEqual(set(properties), set(fn["parameters"]["required"]))
                self.assertFalse(fn["parameters"]["additionalProperties"])
                self.assertTrue(all(p.get("description") for p in properties.values()))

    def test_undocumented_parameter_rejected(self):
        spec = ToolDescription("purpose", "when", "output", "limits")
        with self.assertRaises(ValueError):
            spec.schema("example", {"value": {"type": "string"}})
