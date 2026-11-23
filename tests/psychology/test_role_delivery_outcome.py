"""Role-state changes bind to a completed character response and its actual turn IDs."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.core.chatbot.event_dedup import EventClaim
from services.core.chatbot.final_answer_gate import GENERATION_FAILURE_REPLY, SAFE_REPLY
from services.core.chatbot.reply_notices import GENERATION_TIMEOUT_REPLY
from packages.plugins.psychology import PlanPayload, SocialPlan
from services.core.chatbot.llm.codex_cli import CodexTimeout
from services.core.chatbot.llm.engine import GenerationText, ModelRequestTimeout
from .test_role_state_integration import ALICE, HINT, PERSONA, make_runtime


@pytest.mark.parametrize("ledger", [False, True])
@pytest.mark.parametrize("failure", ["length", "writer_error", "final_gate_error", "private_guard_error"])
def test_failed_generated_exchange_is_visible_but_cannot_change_stance(tmp_path, ledger, failure):
    async def run():
        runtime, planner, writer, store, _ = make_runtime(tmp_path, ledger=ledger)
        sink = AsyncMock()
        try:
            await runtime.process_message(identity=ALICE, text="first", send_text=sink)
            before = store.read(ALICE, PERSONA)
            assert before.revision == 1
            planner.hint = "a different proposed stance"
            if failure == "length":
                writer.generate_response = AsyncMock(return_value=GenerationText("partial", finish_reason="length"))
            elif failure == "writer_error":
                writer.generate_response = AsyncMock(side_effect=OSError("unavailable"))
            elif failure == "final_gate_error":
                writer.generate_response = AsyncMock(return_value=GenerationText("valid draft", finish_reason="stop"))
                runtime.coordinator.final_answer_gate = SimpleNamespace(enforce=AsyncMock(side_effect=RuntimeError()))
            else:
                runtime.coordinator.private_memory_guard = SimpleNamespace(
                    prompt_addendum=lambda *args: "", applies=lambda *args: True, enforce=AsyncMock(side_effect=RuntimeError()))
            assert await runtime.process_message(identity=ALICE, text="second", send_text=sink)
            delivered = sink.await_args.args[0]
            assert delivered not in ("Delivered reply.", "partial", "valid draft")
            assert runtime.coordinator.sessions.get(ALICE.key)[-1].content == delivered
            assert store.read(ALICE, PERSONA) == before
        finally:
            await runtime.close()
    asyncio.run(run())


class GroundedPlanner:
    def __init__(self):
        self.calls = []

    async def plan(self, *, messages, **kwargs):
        source_map = {f"T{i}": f"turn:{turn.message_id}" for i, turn in enumerate(messages, 1)}
        self.calls.append(list(source_map.values()))
        payload = PlanPayload(hint="", relationship_update=f"stance {len(self.calls)}", refs=list(source_map))
        return SocialPlan("ready", payload, source_map=source_map)


@pytest.mark.parametrize("ledger", [False, True])
def test_original_turn_ids_survive_delivery_and_are_reused_by_the_next_plan(tmp_path, ledger):
    async def run():
        runtime, _, _, store, _ = make_runtime(tmp_path, ledger=ledger)
        planner = GroundedPlanner()
        runtime.coordinator.social_reasoner = planner
        try:
            for text in ("first", "second"):
                assert await runtime.process_message(identity=ALICE, text=text, send_text=AsyncMock())
            turns = runtime.coordinator.sessions.get(ALICE.key)
            refs = ["turn:" + turn.message_id for turn in turns]
            assert planner.calls == [refs[:1], refs[:3]]
            assert store.read(ALICE, PERSONA).revision == 2
            if ledger:
                rows = runtime.delivery_ledger.db.execute("SELECT payload FROM delivery ORDER BY rowid").fetchall()
                assert [json.loads(r[0])["role_state_proposal"]["source_refs"] for r in rows] == planner.calls
        finally:
            await runtime.close()
    asyncio.run(run())


def test_retry_after_restart_rehydrates_original_turn_ids(tmp_path):
    async def run():
        runtime, _, _, _, memory = make_runtime(tmp_path)
        planner = GroundedPlanner()
        runtime.coordinator.social_reasoner = planner
        memory.fail = True
        sink = AsyncMock()
        try:
            assert await runtime.process_message(identity=ALICE, text="first", send_text=sink)
            assert len(runtime.delivery_ledger.pending_commits()) == 1
            original = runtime.coordinator.sessions.get(ALICE.key)
        finally:
            await runtime.close()
        restored, _, _, _, _ = make_runtime(tmp_path)
        try:
            await restored.retry_delivery_commits()
            assert restored.coordinator.sessions.get(ALICE.key) == original
            assert planner.calls[0] == ["turn:" + original[0].message_id]
            sink.assert_awaited_once()
            assert not restored.delivery_ledger.pending_commits()
        finally:
            await restored.close()
    asyncio.run(run())


@pytest.mark.parametrize("fast_failure", [OSError("unavailable"), CodexTimeout(1, 1.02, "turn.started")])
def test_successful_main_writer_fallback_still_commits_its_actual_reply(tmp_path, fast_failure):
    async def run():
        runtime, _, _, store, _ = make_runtime(tmp_path)
        fast = SimpleNamespace(generate_response=AsyncMock(side_effect=fast_failure))
        runtime.coordinator.fast_chat_engine = fast
        runtime.coordinator._prefer_fast_writer = lambda *args, **kwargs: True
        sink = AsyncMock()
        try:
            assert await runtime.process_message(identity=ALICE, text="hello", send_text=sink)
            fast.generate_response.assert_awaited_once()
            sink.assert_awaited_once_with("Delivered reply.")
            saved = store.read(ALICE, PERSONA)
            assert saved.revision == 1 and saved.last_reply_text == "Delivered reply."
        finally:
            await runtime.close()
    asyncio.run(run())


@pytest.mark.parametrize("use_fast", [False, True])
@pytest.mark.parametrize("main_failure,expected", [
    (CodexTimeout(1, 1.02, "turn.started"), GENERATION_TIMEOUT_REPLY),
    (ModelRequestTimeout("HTTP ReadTimeout"), GENERATION_TIMEOUT_REPLY),
    (TimeoutError("Codex local deadline expired"), GENERATION_FAILURE_REPLY),
])
def test_only_exhausted_writer_deadline_delivers_reserved_notice(tmp_path, use_fast, main_failure, expected):
    async def run():
        runtime, _, writer, store, _ = make_runtime(tmp_path)
        writer.generate_response = AsyncMock(side_effect=main_failure)
        if use_fast:
            fast = SimpleNamespace(generate_response=AsyncMock(side_effect=CodexTimeout(1, 1.02, "turn.started")))
            runtime.coordinator.fast_chat_engine = fast
            runtime.coordinator._prefer_fast_writer = lambda *args, **kwargs: True
        runtime.coordinator.persona_fallback_address_factory = lambda: "老師"
        sink = AsyncMock()
        try:
            assert await runtime.process_message(identity=ALICE, text="hello", send_text=sink)
            if use_fast:
                fast.generate_response.assert_awaited_once()
            writer.generate_response.assert_awaited_once()
            sink.assert_awaited_once_with("老師，" + expected)
            assert runtime.coordinator.sessions.get(ALICE.key)[-1].content == "老師，" + expected
            assert store.read(ALICE, PERSONA).revision == 0
        finally:
            await runtime.close()
    asyncio.run(run())


def test_text_only_model_explains_image_only_messages_and_keeps_captions(tmp_path):
    async def run():
        runtime, _, writer, _, _ = make_runtime(tmp_path)
        runtime.vision_engine = SimpleNamespace(accepts_images=False, generate_response=AsyncMock())
        sink = AsyncMock()
        try:
            assert await runtime.process_message(identity=ALICE, text="", images=[(b"picture", "image/jpeg")],
                                                 send_text=sink)
            assert "只能讀文字" in sink.await_args.args[0]
            assert not writer.calls
            assert await runtime.process_message(identity=ALICE, text="Caption", images=[(b"picture", "image/jpeg")],
                                                 send_text=sink)
            assert any("Caption" in str(turn.content) for turn in writer.calls[-1]["messages"])
            runtime.vision_engine.generate_response.assert_not_awaited()
        finally:
            await runtime.close()
    asyncio.run(run())


@pytest.mark.parametrize("reply,expected_revision", [
    ("老師，" + GENERATION_FAILURE_REPLY, 0), (SAFE_REPLY, 0),
    ("老師，" + GENERATION_TIMEOUT_REPLY, 0),
    ("I saw the notice: " + GENERATION_FAILURE_REPLY, 1), ("Delivered legacy reply.", 1),
])
def test_version_one_pending_receipt_commits_only_real_character_replies(tmp_path, reply, expected_revision):
    async def run():
        runtime, _, _, store, _ = make_runtime(tmp_path)
        ledger = runtime.delivery_ledger
        sink = AsyncMock()
        try:
            proposal = store.propose(store.read(ALICE, PERSONA), hint=HINT, source_refs=["turn:old-id"],
                                     user_text="original", reply_text=reply)
            payload = ledger.payload(ALICE, ALICE.key, "original", reply, commit=True)
            payload.update(version=1, role_state_proposal=proposal, role_state_user_text="original")
            row = ledger.prepare(payload, [EventClaim("test", "bot", "old-event")])
            assert await runtime.outbox.deliver(row, sink)
            assert await runtime.outbox.deliver(ledger.get(row["id"]), sink)
            sink.assert_awaited_once_with(reply)
            assert runtime.coordinator.sessions.get(ALICE.key)[-1].content == reply
            assert store.read(ALICE, PERSONA).revision == expected_revision
            assert ledger.get(row["id"])["state"] == "committed"
        finally:
            await runtime.close()
    asyncio.run(run())


def test_existing_failed_state_retains_user_words_and_can_be_reconfirmed(tmp_path):
    async def run():
        runtime, planner, _, store, _ = make_runtime(tmp_path)
        try:
            notice = "老師，" + GENERATION_FAILURE_REPLY
            proposal = store.propose(store.read(ALICE, PERSONA), hint=HINT, source_refs=["turn:old"],
                                     user_text="only give suggestions when I ask", reply_text=notice)
            store.commit(proposal, identity=ALICE, user_text=proposal["user_text"], reply_text=notice, delivery_id="historical")
            before = store.read(ALICE, PERSONA)
            visible = before.to_prompt()
            assert visible["last_user_statement"] == proposal["user_text"]
            assert "hint" not in visible and "last_real_exchange" not in visible
            assert before.hint == HINT and before.last_reply_text == notice
            assert await runtime.process_message(identity=ALICE, text="I confirm that preference.", send_text=AsyncMock())
            assert planner.calls[-1]["previous_role_state"] == visible
            after = store.read(ALICE, PERSONA)
            assert after.hint == HINT and after.revision == before.revision + 1
            assert after.to_prompt()["last_real_exchange"]["assistant"] == "Delivered reply."
        finally:
            await runtime.close()
    asyncio.run(run())
