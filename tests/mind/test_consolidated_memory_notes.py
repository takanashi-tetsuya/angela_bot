import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from services.core.chatbot.memory_notes import MemoryNotes, source_ids
from services.core.personal_dialogue_turn import (
    DialogueRead, PersonalDialogueTurn, ReadIntent, ReadDecision, DialogueAnswer,
)


def args(id="school", revision=0, kind="user_fact", content="Language school is for the visa.",
         source_ids=None):
    return {"id": id, "revision": revision, "kind": kind, "content": content,
            "source_ids": source_ids or ["src1"]}


class NotesStoreTests(unittest.TestCase):
    def test_ram_first_update_restore_and_revision(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "notes.json"
            notes = MemoryNotes(path, "123")
            self.assertEqual(notes.upsert(args(), {"src1"}, fact_sources={"src1"})["status"], "ok")
            self.assertFalse(path.exists())
            self.assertIn("Language school", notes.context())
            self.assertEqual(notes.upsert(args(), {"src1"}, fact_sources={"src1"})["status"], "denied")
            updated = notes.upsert(args(revision=1, content="Visa is the main reason."), set())
            self.assertEqual(updated["note"]["revision"], 2)
            notes.close()
            restored = MemoryNotes(path, "123")
            self.assertIn("Visa is the main reason", restored.context())
            self.assertNotIn("Language school", restored.context())
            with self.assertRaises(ValueError):
                MemoryNotes(path, "456")

    def test_sources_kinds_and_path_are_bounded(self):
        with tempfile.TemporaryDirectory() as root:
            notes = MemoryNotes(Path(root) / "notes.json", "123")
            self.assertEqual(notes.upsert(args(id="../escape"), {"src1"}, fact_sources={"src1"})["status"], "denied")
            self.assertEqual(notes.upsert(args(), {"src1"})["status"], "denied")
            self.assertEqual(notes.upsert(args(source_ids=["invented"]), {"src1"})["status"], "denied")
            self.assertEqual(notes.upsert(args(kind="angela_inference"), {"src1"})["status"], "ok")
            self.assertEqual(notes.upsert(args(revision=1), set())["status"], "denied")
            self.assertEqual(notes.upsert(args(revision=1, kind="unconfirmed", content="x"*1001), {"src1"})["status"], "denied")

    def test_forget_source_prevents_inflight_resurrection(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "notes.json"
            notes = MemoryNotes(path, "123")
            notes.upsert(args(), {"src1"}, fact_sources={"src1"})
            notes.close()
            notes.forget_source("src1")
            self.assertNotIn("Language school", MemoryNotes(path, "123").context())
            self.assertEqual(notes.upsert(args(), {"src1"}, fact_sources={"src1"})["status"], "denied")

    def test_source_ids_distinguish_user_from_other_speaker(self):
        turn = NS(messages=[NS(role="user", message_id="current")], memory=NS(raw_result={
            "events":[{"id":"user-source","speaker":"123"},{"id":"assistant-source","speaker":"Angela"}],
            "claims":[{"id":"claim"}],
        }))
        available, facts = source_ids(turn, "123")
        self.assertEqual(available, {"current","user-source","assistant-source","claim"})
        self.assertEqual(facts, {"current","user-source"})


class NotesLoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_model_action_is_bounded_and_returns_observation(self):
        state = PersonalDialogueTurn((DialogueRead.MEMORY_NOTE,))
        intent = ReadIntent("note1", DialogueRead.MEMORY_NOTE, json.dumps(args()))
        provider = Mock(decide=AsyncMock(side_effect=[ReadDecision(intent, ""), DialogueAnswer("了解。")]))
        write = AsyncMock(return_value={"status":"ok"})
        final = await state.run(provider, read_memory=AsyncMock(), read_public_name=AsyncMock(),
                                write_memory_note=write)
        self.assertEqual(final, "了解。")
        write.assert_awaited_once_with(args())
        self.assertEqual(state.available, ())
        # Offered tool declarations stay stable mid-turn to preserve KV-cache prefixes;
        # execution is still blocked via state.available == () and allow_read == False.
        self.assertEqual(state.offered, (DialogueRead.MEMORY_NOTE,))
        self.assertEqual(provider.observe.call_args.args[0].result, {"status":"ok"})
        self.assertFalse(provider.decide.await_args_list[-1].kwargs["allow_read"])

class NotesWriterTests(unittest.IsolatedAsyncioTestCase):
    async def test_next_turn_gets_note_without_recall_and_other_surface_uses_same_store(self):
        from packages.protocol.contracts.identity import PlatformIdentity
        from packages.protocol.contracts.memory import RetrievedMemory
        from packages.protocol.contracts.personal_owner import PersonalOwner, DESKTOP_SESSION
        from services.core.chatbot.chat_service import ConversationCoordinator
        from services.core.chatbot.conversation import ConversationSessionBuffer
        from services.core.chatbot.llm.engine import GenerationText
        from services.core.chatbot.web_terms import TurnNeeds
        from tests.mind.test_native_public_tool import config

        with tempfile.TemporaryDirectory() as root:
            owner = PersonalOwner("123")
            life = NS(allows=owner.allows, writer_notes=lambda *_: (),
                      writer_previous_speech=lambda *_: None, writer_self_state=lambda *_: {})
            memory = NS(backend_name="mem0", recall=AsyncMock(return_value=RetrievedMemory("", {})),
                        recorded_at=lambda: "2026-12-09T00:00:00+00:00")
            engine = NS(configs=[config()], generate_response=AsyncMock(
                return_value=GenerationText("そうね。", finish_reason="stop")))
            store = MemoryNotes(Path(root)/"notes.json", "123")
            host = ConversationCoordinator(chat_engine=engine, memory_system=memory,
                sessions=ConversationSessionBuffer(personal_owner=owner),
                system_prompt_factory=lambda _: "persona", memory_notes=store)
            seen = []
            async def fake_native(engine, **opts):
                note_turn = next(m.content for m in opts["messages"] if
                                 m.content.startswith('{"kind": "consolidated_memory_notes"'))
                seen.append(note_turn)
                if len(seen) == 1:
                    source = note_turn.split("Current human source ID: ")[1]
                    result = await opts["memory_note_upsert"](args(source_ids=[source]))
                    self.assertEqual(result["status"], "ok")
                    opts["on_observation"]("memory_note_upsert", "ok")
                else:
                    self.assertIn("Language school is for the visa.", note_turn)
                return GenerationText("そうね。", finish_reason="stop"), None

            needs = TurnNeeds(memory_scope="none", social_plan=False)
            with patch("services.core.chatbot.public_search_agent.generate_with_public_tool", side_effect=fake_native):
                await host.handle(identity=PlatformIdentity("telegram", "123"), conversation_key=owner.telegram_session,
                    text="我去語言學校主要是為了簽證。", character_life=life, defer_commit=True, turn_needs=needs)
                await host.handle(identity=PlatformIdentity("desktop", "local"), conversation_key=DESKTOP_SESSION,
                    text="你還記得嗎？", character_life=life, defer_commit=True, turn_needs=needs)
                await host.handle(identity=PlatformIdentity("telegram", "456"), conversation_key="telegram:456:root:456",
                    text="你好", character_life=life, defer_commit=True, turn_needs=needs)
            self.assertEqual(len(seen), 2)
            memory.recall.assert_not_awaited()
            self.assertNotIn("Language school", str(engine.generate_response.call_args))

    async def test_native_wire_pairs_note_write_and_final_answer(self):
        import httpx
        from services.core.chatbot.conversation import ChatTurn
        from services.core.chatbot.public_search_agent import generate_with_public_tool
        from tests.mind.test_native_public_tool import config, model_response
        write = AsyncMock(return_value={"status": "ok", "note": {"revision": 1}})
        seen = []
        def handler(request):
            payload = json.loads(request.content)
            seen.append(payload)
            if len(seen) == 1:
                self.assertEqual([t["function"]["name"] for t in payload["tools"]], ["memory_note_upsert"])
                return model_response(calls=[{"id":"note1","type":"function","function":{
                    "name":"memory_note_upsert","arguments":json.dumps(args())}}])
            self.assertEqual(payload["messages"][-1]["role"], "tool")
            self.assertEqual(payload["messages"][-1]["tool_call_id"], "note1")
            self.assertEqual(json.loads(payload["messages"][-1]["content"])["status"], "ok")
            self.assertEqual(payload["tool_choice"], "none")
            return model_response("覚えておくわ。")
        answer, evidence = await generate_with_public_tool(NS(configs=[config()]),
            messages=[ChatTurn("user","記憶を整理する")], system_prompt="persona",
            source_text="記憶を整理する", platform="telegram", public_enabled=False,
            memory_note_upsert=write, transport=httpx.MockTransport(handler))
        self.assertEqual(answer, "覚えておくわ。")
        self.assertIsNone(evidence)
        write.assert_awaited_once_with(args())


if __name__ == "__main__":
    unittest.main()
