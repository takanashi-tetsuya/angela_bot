import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
from pydantic import BaseModel, ValidationError

from services.mind.local_text import LocalTextRoute, LocalThoughtText, load_route
from services.mind.deliberation import LocalThoughtModel


class Reply(BaseModel):
    note: str


class LocalTextTests(unittest.TestCase):
    def test_config_selects_explicit_route_and_resolves_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "model.toml"
            path.write_text("""
[defaults]
provider = "openai"
base_url = "http://127.0.0.1:8080/v1"
api_key_env = "KEY"
[engines.chat_fast]
model = "chat"
[engines.mind]
model = "mind"
""")
            route = load_route(path, {"KEY": "test"})
            self.assertEqual((route.base_url, route.model, route.api_key),
                             ("http://127.0.0.1:8080/v1", "mind", "test"))

    def test_remote_or_non_http_route_rejected(self):
        for url in ("https://example.com/v1", "http://example.com/v1",
                    "http://127.0.0.1.example.com/v1", "http://127.0.0.1/v1?x=y"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                LocalTextRoute(url, "qwen4", "")

    def test_no_remote_fallback_for_private_thought(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "models.toml"
            path.write_text("""
[defaults]
base_url = "http://127.0.0.1:8080/v1"
[[engines.mind]]
model = "local"
[[engines.mind]]
model = "remote"
base_url = "https://example.com/v1"
""")
            with self.assertRaises(ValueError):
                load_route(path)

    def test_schema_and_text_only_request(self):
        def handler(req):
            body = json.loads(req.content)
            self.assertEqual(str(req.url), "http://127.0.0.1:8080/v1/chat/completions")
            self.assertEqual(body["model"], "qwen4")
            self.assertEqual(body["chat_template_kwargs"], {"enable_thinking": False})
            self.assertEqual(body["response_format"]["type"], "json_schema")
            self.assertNotIn("tools", body)
            return httpx.Response(200, json={"choices": [{"finish_reason": "stop",
                "message": {"content": '{"note":"valid"}'}}]})
        model = LocalThoughtText(LocalTextRoute("http://127.0.0.1:8080/v1", "qwen4", ""),
                               transport=httpx.MockTransport(handler))
        result = asyncio.run(model.complete_local_text([{"role": "user", "content": "test"}], Reply, 64))
        self.assertEqual(result, {"note": "valid"})
        with self.assertRaises(ValueError):
            asyncio.run(model.complete_local_text([{"role": "user", "content": [{"type": "image_url"}]}], Reply, 64))

    def test_character_model_never_launches_or_borrows_vision(self):
        class Fake:
            async def complete_local_text(self, messages, schema, max_tokens):
                return {"note": None, "revisit_after": 60}
        provider = LocalThoughtModel(Fake())
        data = {"sources": [{"id": "s1", "evidence_type": "user_report", "text": "test"}],
                "recent_inputs": ["s1"]}
        with patch("services.perception.vision.LocalQwenVision", side_effect=AssertionError("vision launched")):
            result = asyncio.run(provider(data))
        self.assertIsNone(result.note)
        self.assertEqual(result.revisit_after, 60)

    def test_multiline_character_utterance_becomes_a_single_printable_line(self):
        class Fake:
            async def complete_local_text(self, messages, schema, max_tokens):
                return {"note": {"text": "時間について考え直した。", "kind": "hypothesis", "emotion": "neutral",
                                 "audience": "shareable", "links": ["s1"], "utterance": utterance}, "revisit_after": 60}

        data = {"sources": [{"id": "s1", "evidence_type": "user_report", "text": "test"}], "recent_inputs": ["s1"]}
        utterance = "[Message recorded at: 2026-12-11T01:30:16+00:00]\n訂正ありがとう。\r\n\r\nまた考えとく。"
        result = asyncio.run(LocalThoughtModel(Fake())(data))
        self.assertEqual(result.note.utterance, "訂正ありがとう。 また考えとく。")
        self.assertEqual(result.note.text, "時間について考え直した。")
        utterance = "訂正\x00ありがとう。"
        with self.assertRaisesRegex(ValidationError, "Expected a printable line"):
            asyncio.run(LocalThoughtModel(Fake())(data))

    def test_character_revisit_instruction_matches_schema_and_handles_spurious_keep(self):
        from services.mind.deliberation import TODO_INSTRUCTIONS
        for eligible in (False, True):
            with self.subTest(eligible=eligible):
                def handler(req):
                    packet = json.loads(req.content)
                    field = packet["response_format"]["json_schema"]["schema"]["properties"]["revisit_action"]
                    prompt = packet["messages"][0]["content"]
                    self.assertLess(prompt.index(TODO_INSTRUCTIONS), prompt.index("Return revisit_action"))
                    if eligible:
                        self.assertEqual(field["enum"], ["close", "keep"])
                        self.assertIn("Return revisit_action keep", prompt)
                    else:
                        self.assertEqual(field["const"], "close")
                        self.assertIn("Return revisit_action close", prompt)
                        self.assertNotIn("Return revisit_action keep", prompt)
                    return httpx.Response(200, json={"choices": [{"finish_reason": "stop",
                        "message": {"content": '{"note":null,"revisit_after":120,"revisit_action":"keep"}'}}]})

                model = LocalThoughtText(LocalTextRoute("http://127.0.0.1:8080/v1", "qwen4", ""),
                                         transport=httpx.MockTransport(handler))
                data = {"sources": [{"id": "s1", "evidence_type": "authored_note", "text": "test"}],
                        "recent_inputs": [], "revisit": "s1" if eligible else None,
                        "open_followups": ["s1"], "self_todos": []}
                result = asyncio.run(LocalThoughtModel(model)(data))
                self.assertEqual(result.revisit_action, "keep" if eligible else "close")
                self.assertEqual(result.revisit_after, 120)

    def test_inapplicable_revisit_recovery_does_not_hide_other_schema_errors(self):
        class Fake:
            async def complete_local_text(self, messages, schema, max_tokens):
                return {"note": None, "revisit_after": 1, "revisit_action": "keep"}
        data = {"sources": [{"id": "s1", "evidence_type": "user_report", "text": "test"}],
                "recent_inputs": ["s1"], "revisit": None}
        with self.assertRaises(ValidationError):
            asyncio.run(LocalThoughtModel(Fake())(data))

    def test_bootstrap_routes_media_flags(self):
        from scripts import bootstrap_media
        for args, kwargs in ((["--no-vision-models", "--setup-only"], {"vision_enabled": False, "audio_enabled": True}),
                             (["--vision-only", "--setup-only"], {"vision_enabled": True, "audio_enabled": False})):
            with patch("sys.argv", ["bootstrap_media", *args]), patch.object(bootstrap_media, "prepare") as prepare:
                self.assertEqual(bootstrap_media.main(), 0)
                prepare.assert_called_once_with(**kwargs)
        with patch("sys.argv", ["bootstrap_media", "--no-models", "--setup-only"]), patch.object(bootstrap_media, "prepare") as prepare:
            self.assertEqual(bootstrap_media.main(), 0)
            prepare.assert_not_called()


if __name__ == "__main__":
    unittest.main()
