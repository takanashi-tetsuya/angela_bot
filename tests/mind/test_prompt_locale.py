"""English internal instructions, Japanese user-facing diagnostic responses."""
import asyncio
import os
from pathlib import Path
import re
import tomllib
import unittest
from unittest.mock import AsyncMock, patch

from packages.protocol.contracts.identity import PlatformIdentity
from services.core.chatbot import host_diagnostics as diag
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

    def test_natural_phrasings_reach_the_model_without_a_slash_command(self):
        phrases = (
            "幫我看看我電腦的 GPU 是不是快滿了",
            "我想知道現在顯存用了多少",
            "今のGPUメモリの使用量を確認して",
            "How much VRAM is used right now?",
        )
        for phrase in phrases:
            with self.subTest(phrase=phrase):
                self.assertTrue(diag._intent(phrase) == "gpu" or diag._candidates(phrase) == ("gpu",))
        who = PlatformIdentity("desktop", "local")
        with patch.dict(os.environ, {"ANGELA_HOST_DIAGNOSTICS": "1"}, clear=True):
            with patch.object(diag, "_model_choice", new=AsyncMock(return_value="gpu")) as choose:
                with patch.object(diag, "_execute", return_value=diag.DiagnosticResult(True, "GPU result")) as execute, patch.object(diag, "_narrate", new=AsyncMock(return_value="確認したわ。")):
                    reply = asyncio.run(diag.diagnostic_reply(who, phrases[0], "desktop:local:session:default"))
                    self.assertIn("確認したわ", reply)
                    choose.assert_awaited_once()
                    execute.assert_called_once_with("gpu_usage")
        self.assertEqual(diag._candidates("幫我看看GPU和RAM"), ())
        self.assertEqual(diag._candidates("幫我看看GPU; arbitrary command"), ())

    def test_raw_output_preserves_actual_values(self):
        output = "name, memory.total [MiB], memory.used [MiB], utilization.gpu [%], temperature.gpu\nNVIDIA GeForce RTX 3090, 24576 MiB, 21000 MiB, 20 %, 35"
        answer = diag._format_result("gpu_usage", output)
        self.assertIn("24576 MiB, 21000 MiB", answer)
        self.assertIn("20 %, 35", answer)
        self.assertNotIn("確認したわ", answer)
        self.assertIn("memory.total", answer)
        self.assertFalse(looks_like_japanese(answer))
        self.assertFalse(looks_like_japanese("そうね、我可以幫你查看顯存。"))
        self.assertTrue(looks_like_japanese("GPUメモリの使用量を確認したわ。"))
        self.assertTrue(looks_like_japanese("「你可以」と書かれているわ。"))


if __name__ == "__main__":
    unittest.main()
