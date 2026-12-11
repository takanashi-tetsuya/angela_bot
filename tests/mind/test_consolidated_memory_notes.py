import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from services.core.chatbot.memory_notes import MemoryNotes, source_ids
from services.core.personal_dialogue_turn import (
    DialogueRead, PersonalDialogueTurn, ReadIntent, ReadDecision, DialogueAnswer, DialogueStopped,
)


def args(id="school", revision=0, kind="user_fact", content="Language school is for the visa.",
         source_ids=None):
    return {"id": id, "revision": revision, "kind": kind, "content": content,
            "source_ids": source_ids or ["src1"]}


class NotesStoreTests(unittest.TestCase):
    def test_independent_notes_need_no_sources_and_known_facts_keep_theirs(self):
        with tempfile.TemporaryDirectory() as root:
            notes = MemoryNotes(Path(root) / "notes.json", "123")
            independent = {"id": "research", "revision": 0, "kind": "angela_inference", "content": "Read the second review later."}
            saved = notes.upsert(independent, ())
            self.assertEqual(saved["note"]["source_ids"], [])
            self.assertEqual(notes.upsert({**independent, "id": "fact", "kind": "user_fact"}, ())["status"], "denied")

            fact = notes.upsert(args(), {"src1"}, fact_sources={"src1"})["note"]
            revised = {"id": fact["id"], "revision": fact["revision"], "kind": fact["kind"], "content": "Visa is the main reason."}
            updated = notes.upsert(revised, ())
            self.assertEqual(updated["note"]["source_ids"], ["src1"])
            notes.forget_source("src1")
            self.assertEqual([note["id"] for note in notes.snapshot_notes()], ["research"])

    def test_deleting_a_legacy_note_is_durable_and_recreation_rejects_stale_actions(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "notes.json"
            path.write_text(json.dumps({"version": 1, "owner": "123", "notes": [args(revision=7)]}))
            notes = MemoryNotes(path, "123")
            self.assertEqual(notes.delete({"id": "school", "revision": 6})["current"]["revision"], 7)
            with patch("services.core.chatbot.memory_notes.os.replace", side_effect=OSError("read-only")):
                with self.assertRaises(OSError):
                    notes.delete({"id": "school", "revision": 7})
            self.assertEqual(notes.snapshot_notes()[0]["id"], "school")
            self.assertEqual(notes.delete({"id": "school", "revision": 7})["status"], "ok")
            restored = MemoryNotes(path, "123")
            self.assertEqual(restored.snapshot_notes(), [])
            self.assertEqual(restored.delete({"id": "school", "revision": 7})["status"], "empty")
            saved = restored.upsert(args(kind="angela_inference", content="A new draft."), {"src1"})
            self.assertGreater(saved["note"]["revision"], 7)
            self.assertEqual(restored.delete({"id": "school", "revision": 7})["status"], "denied")
            self.assertEqual(restored.upsert(args(revision=7), {"src1"})["status"], "denied")

    def test_activity_archive_keeps_note_receipts_without_replaying_old_text(self):
        from services.core.chatbot.recent_context import RecentContextStore

        with tempfile.TemporaryDirectory() as root:
            store = RecentContextStore(Path(root) / "archive.sqlite", archive=True)
            self.addCleanup(store.close)
            activity = json.dumps({"tool": "memory_note_upsert", "arguments": {"id": "draft", "content": "private note body"},
                                   "result": {"status": "ok", "note": {"id": "draft", "revision": 3, "content": "private note body"}}})
            with store._disk(write=True) as db:
                db.execute("INSERT INTO agent_activity VALUES (?, ?, ?, ?, ?, ?)", ("scope", "source", "old", 1, activity, 1))
            store.record_agent_activity("scope", "source", "new", at=2, source_at=1, content=activity, desktop_only=True)
            _, rows = store.read_agent_history("scope", desktop=True)
            self.assertEqual(len(rows), 2)
            for row in rows:
                self.assertNotIn("private note body", row["content"])
                self.assertEqual(json.loads(row["content"])["result"]["note"], {"id": "draft", "revision": 3})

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
    async def test_note_updates_can_keep_running_until_explicit_end(self):
        state = PersonalDialogueTurn((DialogueRead.MEMORY_NOTE, DialogueRead.END_TURN))
        invalid = json.dumps(args(source_ids=["wrong"]))
        decisions = [ReadDecision(ReadIntent(f"badnote{i}", DialogueRead.MEMORY_NOTE, invalid), "") for i in range(4)]
        for revision in range(24):
            fields = args(source_ids=["selected"], revision=revision, content=f"School visa note, revision {revision + 1}.")
            decisions.append(ReadDecision(ReadIntent(f"note{revision}", DialogueRead.MEMORY_NOTE, json.dumps(fields)), ""))
        decisions.append(ReadDecision(ReadIntent("end", DialogueRead.END_TURN, "{}"), ""))
        provider = Mock(decide=AsyncMock(side_effect=decisions))
        with tempfile.TemporaryDirectory() as root:
            notes = MemoryNotes(Path(root) / "notes.json", "123")

            async def save(fields):
                return notes.upsert(fields, {"selected"}, fact_sources={"selected"})

            final = await state.run(provider, read_memory=AsyncMock(), read_public_name=AsyncMock(), write_memory_note=save)
            self.assertEqual(final, DialogueStopped(explicit=True))
            self.assertEqual([outcome.result["status"] for outcome in state.outcomes], ["denied"] * 4 + ["ok"] * 25)
            self.assertEqual(state.outcomes[0].result["invalid_source_ids"], ["wrong"])
            self.assertEqual(state.outcomes[-2].result["note"]["revision"], 24)
            self.assertEqual(json.loads(notes.context())["notes"][0]["source_ids"], ["selected"])
            self.assertIn(DialogueRead.MEMORY_NOTE, state.available)

    async def test_model_action_returns_observation_and_keeps_tool_available(self):
        state = PersonalDialogueTurn((DialogueRead.MEMORY_NOTE,))
        intent = ReadIntent("note1", DialogueRead.MEMORY_NOTE, json.dumps(args()))
        provider = Mock(decide=AsyncMock(side_effect=[ReadDecision(intent, ""), DialogueAnswer("了解。")]))
        write = AsyncMock(return_value={"status":"ok"})
        final = await state.run(provider, read_memory=AsyncMock(), read_public_name=AsyncMock(),
                                write_memory_note=write)
        self.assertEqual(final, "了解。")
        write.assert_awaited_once_with(args())
        self.assertEqual(state.available, (DialogueRead.MEMORY_NOTE,))
        self.assertEqual(state.offered, state.available)
        self.assertEqual(provider.observe.call_args.args[0].result, {"status":"ok"})
        self.assertTrue(provider.decide.await_args_list[-1].kwargs["allow_read"])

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
                elif len(seen) == 2:
                    self.assertIn("Language school is for the visa.", note_turn)
                    self.assertEqual(await opts["memory_note_delete"]({"id": "school", "revision": 1}),
                                     {"status": "ok", "id": "school", "deleted_revision": 1})
                else:
                    self.assertNotIn("Language school is for the visa.", note_turn)
                return GenerationText("そうね。", finish_reason="stop"), None

            needs = TurnNeeds(memory_scope="none", social_plan=False)
            with patch("services.core.chatbot.public_search_agent.generate_with_public_tool", side_effect=fake_native):
                await host.handle(identity=PlatformIdentity("telegram", "123"), conversation_key=owner.telegram_session,
                    text="我去語言學校主要是為了簽證。", character_life=life, defer_commit=True, turn_needs=needs)
                await host.handle(identity=PlatformIdentity("desktop", "local"), conversation_key=DESKTOP_SESSION,
                    text="你還記得嗎？", character_life=life, defer_commit=True, turn_needs=needs)
                await host.handle(identity=PlatformIdentity("telegram", "123"), conversation_key=owner.telegram_session,
                    text="整理完成了嗎？", character_life=life, defer_commit=True, turn_needs=needs)
                await host.handle(identity=PlatformIdentity("telegram", "456"), conversation_key="telegram:456:root:456",
                    text="你好", character_life=life, defer_commit=True, turn_needs=needs)
            self.assertEqual(len(seen), 3)
            memory.recall.assert_not_awaited()
            self.assertNotIn("Language school", str(engine.generate_response.call_args))

    async def test_native_wire_pairs_note_write_and_final_answer(self):
        import httpx
        from services.core.chatbot.conversation import ChatTurn
        from services.core.chatbot.public_search_agent import generate_with_public_tool
        from tests.mind.test_native_public_tool import config, model_response
        write = AsyncMock(return_value={"status": "ok", "note": {"revision": 1}})
        delete = AsyncMock(return_value={"status": "ok", "id": "school", "deleted_revision": 1})
        seen = []
        def handler(request):
            payload = json.loads(request.content)
            seen.append(payload)
            if len(seen) == 1:
                self.assertEqual([t["function"]["name"] for t in payload["tools"]], ["memory_note_upsert", "memory_note_delete"])
                self.assertNotIn("source_ids", payload["tools"][0]["function"]["parameters"]["required"])
                return model_response(calls=[{"id":"note1","type":"function","function":{
                    "name":"memory_note_upsert","arguments":json.dumps(args())}}])
            self.assertEqual(payload["messages"][-1]["role"], "tool")
            self.assertEqual(json.loads(payload["messages"][-1]["content"])["status"], "ok")
            self.assertEqual(payload["tool_choice"], "auto")
            if len(seen) == 2:
                self.assertEqual(payload["messages"][-1]["tool_call_id"], "note1")
                return model_response(calls=[{"id": "delete1", "type": "function", "function": {
                    "name": "memory_note_delete", "arguments": json.dumps({"id": "school", "revision": 1})}}])
            self.assertEqual(payload["messages"][-1]["tool_call_id"], "delete1")
            return model_response("削除したわ。")
        answer, evidence = await generate_with_public_tool(NS(configs=[config()]),
            messages=[ChatTurn("user","記憶を整理する")], system_prompt="persona",
            source_text="記憶を整理する", platform="telegram", public_enabled=False,
            memory_note_upsert=write, memory_note_delete=delete, transport=httpx.MockTransport(handler))
        self.assertEqual(answer, "削除したわ。")
        self.assertIsNone(evidence)
        write.assert_awaited_once_with(args())
        delete.assert_awaited_once_with({"id": "school", "revision": 1})


if __name__ == "__main__":
    unittest.main()
