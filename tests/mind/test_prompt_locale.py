"""English internal instructions, Japanese user-facing responses."""
from pathlib import Path
import re
import tomllib
import unittest

from services.core.chatbot.prompts import chat_prompts
from services.core.chatbot.reply_language import JAPANESE_INSTRUCTION, looks_like_japanese

ROOT = Path(__file__).resolve().parents[2]
_CJK = re.compile(r"[\u3400-\u9fff\u3040-\u30ff]")


class PromptLocaleTests(unittest.TestCase):
    def test_primary_configuration_and_writer_instructions_are_english(self):
        cfg = tomllib.loads((ROOT / "services/core/chatbot/prompts/system_prompts.toml").read_text())
        for section, fields in cfg.items():
            for name, value in fields.items():
                if name != "private_memory_emergency_reply":
                    self.assertIsNone(_CJK.search(value), (section, name))
        profile = tomllib.loads((ROOT / "services/core/chatbot/prompts/angela_initial.toml").read_text())["persona"]
        self.assertEqual(profile["reply_language"], "ja")
        for value in [profile["description"], profile["style"], *profile["voice"].values(), *profile["perspective"].values()]:
            self.assertIsNotNone(_CJK.search(value))
        self.assertIn("Japanese", JAPANESE_INSTRUCTION)
        self.assertNotIn("/diag", cfg["chat"]["rules"])

    def test_memory_labels_are_english_but_evidence_preserved(self):
        context = chat_prompts.render_domain_memory_section("user", "")
        prompt = chat_prompts.render_persona_system_prompt(
            name="Angela", description="Companion", style="Japanese", memory_context=context)
        self.assertIn("PRIVATE MEMORY BOUNDARY", prompt)
        self.assertIsNone(_CJK.search(prompt))
        result = chat_prompts.render_memory_context({"evidence_episodes": [{"text": "青いノート", "evidence_origin": "source",
                                                                             "epistemic_status": "observed"}]}, domain="user:42")
        self.assertIn("青いノート", result)
        self.assertIn("EARLIER CONVERSATION", result)

    def test_japanese_reply_detection(self):
        self.assertFalse(looks_like_japanese("Tool: utc_time\nStatus: success\n2026-12-09T11:00:00Z"))
        self.assertFalse(looks_like_japanese("そうね、我可以幫你查看顯存。"))
        self.assertTrue(looks_like_japanese("コマンドを実行して結果を確認したわ。"))
        self.assertTrue(looks_like_japanese("「你可以」と書かれているわ。"))


if __name__ == "__main__":
    unittest.main()
