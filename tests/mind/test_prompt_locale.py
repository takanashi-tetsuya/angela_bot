"""English internal instructions, Japanese user-facing responses."""
from pathlib import Path
import os
import re
import tomllib
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from packages.protocol.contracts.identity import PlatformIdentity
from packages.protocol.contracts.memory import MemoryRoute, RetrievedMemory
from packages.protocol.contracts.personal_owner import DESKTOP_SESSION
from services.core.chatbot.chat_service import ConversationCoordinator
from services.core.chatbot.conversation import ChatTurn, ConversationSessionBuffer
from services.core.chatbot.llm.engine import LLMConfig, LLMEngine
from services.core.chatbot.persona import (
    angela_profile, get_dynamic_system_prompt, get_speaking_persona_prompt, use_persona,
)
from services.core.chatbot.prompts import chat_prompts
from services.core.chatbot.reply_language import JAPANESE_INSTRUCTION, looks_like_japanese
from services.core.chatbot.tool_description import TOOL_OBSERVATION_GUIDANCE
from services.core.chatbot.role_guidance import RoleGuidance
from services.core.chatbot.turn import IncomingTurn, RecalledTurn
from services.core.chatbot.writer import prepare_writer
from tests.mind.test_native_public_tool import config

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

    def test_speaking_persona_uses_the_configured_language_once(self):
        with use_persona(angela_profile()):
            self.assertEqual(get_speaking_persona_prompt().count(JAPANESE_INSTRUCTION), 1)


class ScopedWriterPromptTests(unittest.IsolatedAsyncioTestCase):
    async def test_fixed_prefix_precedes_history_and_variable_context_on_nonpersonal_turns(self):
        from services.core.chatbot.web_answer import WebEvidence
        from services.core.chatbot.web_search import SearchResult
        engine = NS(configs=[config()], generate_response=AsyncMock())
        who = PlatformIdentity("telegram", "42")
        host = ConversationCoordinator(chat_engine=engine, memory_system=NS(backend_name="mem0"),
                                       sessions=ConversationSessionBuffer(), system_prompt_factory=get_dynamic_system_prompt)
        history = [ChatTurn("user", "historical input", added_at=1000),
                   ChatTurn("assistant", "historical response", added_at=1001)]

        async def build(text, memory, clock, *, web=None):
            request = IncomingTurn(who, text, text, "room", None, None, "", web, None, None)
            route = MemoryRoute(True, False, False, "fixture")
            turn = RecalledTurn(request, NS(route=route, retrieval_question=text),
                                RetrievedMemory(memory), [*history, ChatTurn("user", text, added_at=1002)],
                                uuid4().hex, None, None, {})
            with patch("services.core.chatbot.writer.clock_prompt", return_value=clock):
                return (await prepare_writer(host, turn, RoleGuidance("role-" + text, "", None, None, {}))).options

        with use_persona(angela_profile()):
            first = await build("first", "recall A", "clock A")
            second = await build("second", "recall B", "clock B")
            search = await build("query", "", "clock C", web=WebEvidence("query", (
                SearchResult("Title", "excerpt", "https://example.org"),), "ja"))
        self.assertEqual(first["system_prompt"], second["system_prompt"])
        self.assertEqual(first["system_prompt"], search["system_prompt"])
        self.assertTrue(first["system_prompt"].startswith(TOOL_OBSERVATION_GUIDANCE))
        self.assertEqual(first["messages"][:2], second["messages"][:2])
        for packet, marker, original in ((first, "recall A", "first"), (second, "recall B", "second")):
            self.assertNotIn(marker, packet["system_prompt"])
            self.assertTrue(packet["messages"][-2].content.startswith("TURN CONTEXT"))
            self.assertIn(marker, packet["messages"][-2].content)
            self.assertEqual(packet["messages"][-1].content,
                             f"[Message recorded at: 1970-01-01T00:16:42+00:00]\n{original}")
        self.assertIn("public web lookup", search["messages"][-2].content)

    async def test_same_personal_prompt_and_history_for_local_and_remote_writers(self):
        local = LLMEngine([config()])
        remote = LLMEngine([
            LLMConfig(provider="openai", model_name=name, base_url="https://api.openai.com/v1")
            for name in ("gpt-5.4", "gpt-5.4-mini")
        ])
        who = PlatformIdentity("desktop", "local")
        life = NS(allows=lambda *_: True, writer_notes=lambda *_: (),
                  writer_previous_speech=lambda *_: None, writer_self_state=lambda *_: {})
        recent = [ChatTurn("user" if i % 2 == 0 else "assistant", f"history {i}") for i in range(24)]
        latest = ChatTurn("user", "我之前說過什麼？", added_at=1001, recorded_at=1000)
        context = NS(configs=[config()], generate_response=AsyncMock(
            return_value='{"focus_ids":["' + recent[-2].message_id + '"],"query":null}'))
        request = IncomingTurn(who, latest.content, latest.content, DESKTOP_SESSION,
                               None, None, "", None, None, None, character_life=life)
        plan = NS(route=MemoryRoute(True, False, False, "fixture"), retrieval_question=latest.content)
        memory = RetrievedMemory("earlier recall", {"events": [{"id": "old", "original": "earlier recall"}]})

        async def build(engine):
            host = ConversationCoordinator(
                chat_engine=engine, context_engine=context, memory_system=NS(backend_name="mem0"),
                sessions=ConversationSessionBuffer(512), system_prompt_factory=get_dynamic_system_prompt,
            )
            turn = RecalledTurn(request, plan, memory, [*recent, latest], uuid4().hex, None, None, {})
            writer = await prepare_writer(host, turn, RoleGuidance("", "", None, None, {}))
            return writer.options

        with use_persona(angela_profile()), patch("services.core.chatbot.writer.clock_prompt", return_value="CURRENT CLOCK: fixture"), patch.dict(os.environ, {"ANGELA_PROSPECTIVE_RECALL": "1"}):
            local_options, remote_options = await build(local), await build(remote)
        self.assertEqual(local_options["system_prompt"], remote_options["system_prompt"])
        self.assertTrue(local_options["system_prompt"].startswith(TOOL_OBSERVATION_GUIDANCE))
        def messages(options):
            return [(m.role, m.content) for m in options["messages"]]
        self.assertEqual(messages(local_options), messages(remote_options))
        self.assertEqual(remote_options["messages"][:24], [m.as_history_message() for m in recent])
        self.assertIn("Before asking the user a question", remote_options["system_prompt"])
        self.assertIn("search for the answer before asking", remote_options["system_prompt"])
        self.assertTrue(all(m.content.startswith("[History recorded at: ") for m in remote_options["messages"][:24]))
        self.assertTrue(all(not m.content.startswith("[History recorded at: ") for m in remote_options["messages"][24:]))
        self.assertIn("earlier recall", remote_options["messages"][-3].content)
        self.assertIn("prospective_memory_evidence", remote_options["messages"][-2].content)
        self.assertEqual(context.generate_response.await_count, 2)
        last = remote_options["messages"][-1]
        self.assertEqual(last.role, "user")
        self.assertEqual(last.content, "[Message recorded at: 1970-01-01T00:16:40+00:00]\n我之前說過什麼？")

    async def test_specialized_guidance_is_turn_local_and_language_is_configured_once(self):
        engine = NS(configs=[config()], generate_response=None)
        # The test only prepares requests and does not call any model or tool.
        async def unexpected_generation(*args, **kwargs):
            raise AssertionError("Prompt inspection must not invoke a model")
        engine.generate_response = unexpected_generation
        host = ConversationCoordinator(
            chat_engine=engine, memory_system=NS(backend_name="mem0"),
            sessions=ConversationSessionBuffer(), system_prompt_factory=get_dynamic_system_prompt,
        )
        identity = PlatformIdentity("desktop", "local")
        life = NS(allows=lambda who, session: who == identity and session == DESKTOP_SESSION,
                  writer_notes=lambda *_: (), writer_previous_speech=lambda *_: None,
                  writer_self_state=lambda *_: {})

        async def build(text, *, knowledge=False, speaker=identity, session=DESKTOP_SESSION):
            request = IncomingTurn(speaker, text, text, session, None, None, "", None, None, None,
                                   character_life=life)
            turn = RecalledTurn(
                request, NS(route=MemoryRoute(False, False, knowledge, "fixture"), retrieval_question=text),
                RetrievedMemory(""), [ChatTurn("user", text)], uuid4().hex, None, None, {},
            )
            writer = await prepare_writer(host, turn, RoleGuidance("", "", None, None, {}))
            return writer.options

        with use_persona(angela_profile()), patch.dict(os.environ, {
            "ANGELA_PROSPECTIVE_RECALL": "0", "ANGELA_WEATHER_ENABLED": "1", "ANGELA_REVIEWED_TESTS": "1",
            "ANGELA_TELEGRAM_MIND_USER_ID": "123",
        }):
            casual = await build("こんにちは")
            knowledge = await build("作品について教えて", knowledge=True)
            weather = await build("你能查天氣嗎？")
            registered_test = await build("你能執行單元測試嗎？")
            foreign = await build("Can you check weather and the registered unit test?",
                                  speaker=PlatformIdentity("telegram", "42"), session="telegram:42:root:42")
            with patch.dict(os.environ, {"ANGELA_WEATHER_ENABLED": "0", "ANGELA_REVIEWED_TESTS": "0"}):
                disabled = await build("Weather and registered test availability")

        system = casual["system_prompt"]
        self.assertEqual(system.count(JAPANESE_INSTRUCTION), 1)
        self.assertEqual(system.count("REFERENCE DATA"), 1)
        self.assertEqual(system.count(TOOL_OBSERVATION_GUIDANCE), 1)
        self.assertIn("Expand and organize a detailed answer", system)
        self.assertNotIn("KNOWLEDGE EVIDENCE", system)
        self.assertNotIn("/test_review", system)
        self.assertNotIn("fixed public weather service", system)
        for row in (knowledge, weather, registered_test, disabled):
            self.assertEqual(row["system_prompt"], system)

        def context(options):
            return next(m.content for m in options["messages"] if m.content.startswith("TURN CONTEXT"))

        self.assertNotIn("KNOWLEDGE EVIDENCE", context(casual))
        self.assertIn(chat_prompts.KNOWLEDGE_EVIDENCE_ADDENDUM, context(knowledge))
        self.assertNotIn("fixed public weather service", context(casual))
        self.assertIn("fixed public weather service", context(weather))
        self.assertIn("/test_review", context(registered_test))
        self.assertIn("requires human approval", context(registered_test))
        self.assertIn("weather lookup is not enabled", context(disabled))
        self.assertIn("registered-test feature is not enabled", context(disabled))
        self.assertIn("weather lookup is not enabled", context(foreign))
        self.assertNotIn("/test_review", context(foreign))
        self.assertNotIn("weather lookup is not enabled", foreign["system_prompt"])
        self.assertNotIn(chat_prompts.PRIVATE_REFERENCE_GUIDANCE, foreign["system_prompt"])


if __name__ == "__main__":
    unittest.main()
