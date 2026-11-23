"""Compact social guidance and coordinator boundaries, with model I/O replaced.

These checks establish transport/grounding boundaries, not ToM semantic quality.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from packages.plugins.psychology import PlanPayload, SocialReasoner
from packages.plugins.psychology.sources import build_packet
from services.core.chatbot.llm.engine import GenerationText
from packages.plugins.psychology.contracts import PlannerMessage
from packages.protocol.contracts.memory import RetrievedMemory
from services.core.chatbot.conversation import ChatTurn


PRIVATE_HINT = "PRIVATE_GUIDANCE: prefer the user's current correction over older recalled preferences."
CURRENT = "Correction: I prefer tea now, not coffee."
PERSONA = "PRIVATE_PERSONA: Existing writer style, never planner evidence."


def payload(ref="T1"):
    return {"hint": PRIVATE_HINT, "refs": [ref]}


class FakeEngine:
    progress_streaming = True

    def __init__(self, response=None):
        self.response = payload() if response is None else response
        self.calls = []

    async def generate_response(self, **kwargs):
        self.calls.append(kwargs)
        result = self.response(kwargs) if callable(self.response) else self.response
        if isinstance(result, Exception):
            raise result
        return json.dumps(result) if isinstance(result, dict) else result


def run_plan(engine, *, messages=None, memory=None, persona="", previous_role_state=None):
    return asyncio.run(SocialReasoner(engine).plan(
        messages=messages if messages is not None else [ChatTurn("user", CURRENT, "current")],
        memory=memory if memory is not None else RetrievedMemory(""), persona=persona,
        previous_role_state=previous_role_state))


def test_compact_plan_uses_one_call_without_output_token_cap_or_total_deadline():
    engine = FakeEngine()
    plan = run_plan(engine)
    assert isinstance(plan.payload, PlanPayload)
    assert plan.payload.model_dump() == {**payload(), "relationship_update": ""}
    assert plan.status == "ready"
    assert not hasattr(plan, "selected")
    assert len(engine.calls) == 1
    request = engine.calls[0]
    assert all(isinstance(turn, PlannerMessage) for turn in request["messages"])
    assert request["task_context"] == "social:roleplay-state"
    assert "deadline_seconds" not in request
    assert "max_tokens" in request["request_options"]
    assert request["request_options"]["max_tokens"] is None
    assert request["request_options"]["response_format"] == {"type": "json_object"}
    assert "JSON" in request["system_prompt"]


def test_empty_guidance_is_a_valid_ready_noop_not_failed_planning():
    engine = FakeEngine({"hint": "", "refs": []})
    plan = run_plan(engine)
    assert plan.status == "ready"
    assert plan.failure_reason is None
    assert plan.payload.model_dump() == {"hint": "", "relationship_update": "", "refs": []}
    assert plan.prompt_addendum() == ""
    assert plan.metadata()["has_guidance"] is False
    assert plan.metadata()["source_count"] == 0
    assert len(engine.calls) == 1


def test_relationship_changes_require_new_attributable_input():
    data = {"hint": "", "relationship_update": "Ask before speaking for me.", "refs": ["M1"]}
    memory = RetrievedMemory("", raw_result={"knowledge": [{"id": "story", "memory": "A fictional argument."}]})
    plan = run_plan(FakeEngine(data), memory=memory)
    assert plan.failure_reason == "ungrounded_relationship_update"
    assert not plan.prompt_addendum()
    turns = [ChatTurn("user", "I am sorry.", "prior"),
             ChatTurn("user", "[Generated description: someone looks sorry]", "photo", source_user_text="")]
    for candidate in ("T1", "T2", "T3"):
        plan = run_plan(FakeEngine({**data, "refs": [candidate]}), messages=turns)
        assert plan.failure_reason == "ungrounded_relationship_update"
    plan = run_plan(FakeEngine({**data, "refs": ["T1"]}))
    assert plan.status == "ready"
    assert plan.metadata()["has_guidance"]
    assert json.loads(plan.prompt_addendum().split("\n")[-1])["relationship_update"] == data["relationship_update"]


@pytest.mark.parametrize("unknown", ["M999", "T999", "persona", "actor_context", "previous_role_state", "turn:current"])
def test_unknown_handles_fail_closed_including_persona_and_original_ids(unknown):
    data = payload()
    data["refs"].append(unknown)
    engine = FakeEngine(data)
    plan = run_plan(engine)
    assert plan.status == "invalid_or_unavailable"
    assert plan.payload is None
    assert plan.prompt_addendum() == ""
    assert plan.failure_reason == "unknown_source_reference"
    assert len(engine.calls) == 1


@pytest.mark.parametrize("data", [
    {"refs": ["T1"]},
    {"hint": "A valid hint."},
    {"hint": 1, "refs": ["T1"]},
    {"hint": None, "refs": ["T1"]},
    {"hint": "A valid hint.", "refs": "T1"},
    {"hint": "A valid hint.", "refs": [1]},
    {"hint": "A valid hint.", "refs": []},
    {"hint": "A valid hint.", "refs": ["T1", "T1"]},
    {"hint": "", "refs": ["T1"]},
    {"hint": " \t\n", "refs": []},
    {"hint": " ", "refs": ["T1"]},
    {"hint": "A valid hint.", "refs": ["T1"], "persona": "Invented persona"},
    {"hint": "A valid hint.", "refs": ["T1"], "partner_hypotheses": []},
    {"hint": "A valid hint.", "refs": ["T1"], "candidates": []},
])
def test_malformed_guidance_fails_closed_without_repair_or_retry(data):
    engine = FakeEngine(data)
    plan = run_plan(engine)
    assert plan.status == "invalid_or_unavailable"
    assert plan.payload is None
    assert plan.prompt_addendum() == ""
    assert len(engine.calls) == 1


@pytest.mark.parametrize("hint", ["x" * 161, "長提醒，不因字數而刪除。" * 1000])
def test_long_hints_are_preserved_without_a_character_cap(hint):
    plan = run_plan(FakeEngine({"hint": hint, "refs": ["T1"]}))
    assert plan.status == "ready"
    assert plan.payload.hint == hint
    assert json.loads(plan.prompt_addendum().split("\n")[-1])["hint"] == hint


def test_reference_boundaries_accept_eight_distinct_sources_but_not_nine():
    messages = [ChatTurn("user", f"Statement {i}", str(i)) for i in range(9)]
    data = {"hint": "x" * 160, "refs": [f"T{i}" for i in range(1, 9)]}
    plan = run_plan(FakeEngine(data), messages=messages)
    assert plan.status == "ready"
    assert plan.payload.model_dump() == {**data, "relationship_update": ""}
    assert plan.metadata()["source_count"] == 8
    data["refs"].append("T9")
    engine = FakeEngine(data)
    plan = run_plan(engine, messages=messages)
    assert plan.status == "invalid_or_unavailable"
    assert len(engine.calls) == 1


@pytest.mark.parametrize("raw", ["not json", "```json\n{}\n```", "{}", "[]",
                                  RuntimeError("api_key=SECRET_PROVIDER_VALUE")])
def test_transport_or_json_failure_has_no_private_metadata(raw):
    engine = FakeEngine(raw)
    plan = run_plan(engine)
    assert plan.status == "invalid_or_unavailable"
    assert plan.prompt_addendum() == ""
    assert "SECRET_PROVIDER_VALUE" not in json.dumps(plan.metadata())
    assert len(engine.calls) == 1


def test_packet_preserves_roles_and_evidence_with_actor_context_separate():
    messages = [ChatTurn("user", "I used to prefer coffee.", "old"),
                ChatTurn("assistant", "You like coffee.", "assistant"),
                ChatTurn("user", CURRENT, "current")]
    memory = RetrievedMemory("not duplicated", raw_result={"memories": [
        {"id": "old-preference", "memory": "Old preference: coffee."}]})
    data = {"hint": PRIVATE_HINT, "refs": ["T3", "M1"]}
    engine = FakeEngine(data)
    plan = run_plan(engine, messages=messages, memory=memory, persona=PERSONA)
    assert plan.status == "ready"
    request = engine.calls[0]
    packet = json.loads(request["messages"][0].content)
    assert packet["sources"][:3] == [
        {"id": "T" + str(i), "role": t.role, "content": t.content}
        for i, t in enumerate(messages, 1)]
    assert packet["sources"][-1] == {
        "id": "M1", "role": "recalled_user_statement", "content": "Old preference: coffee."}
    assert plan.source_map == {"T1": "turn:old", "T2": "turn:assistant", "T3": "turn:current",
                               "M1": "memory:old-preference"}
    assert "turn:current" not in request["messages"][0].content
    assert "memory:old-preference" not in request["messages"][0].content
    assert "persona" not in packet
    assert packet["actor_context"] == PERSONA
    assert packet["previous_role_state"] is None
    assert PERSONA not in json.dumps(packet["sources"])
    assert packet["output_schema"]["properties"]["refs"]["items"]["enum"] == ["T1", "T2", "T3", "M1"]
    guidance = json.loads(plan.prompt_addendum().split("\n")[-1])
    assert guidance == {"hint": PRIVATE_HINT, "refs": ["turn:current", "memory:old-preference"]}
    assert plan.metadata()["source_count"] == 2


def test_delivered_opinion_can_ground_a_turn_hint_without_becoming_relationship_evidence():
    turns = [ChatTurn("assistant", "I would take the longer scenic route.", "earlier-choice"),
             ChatTurn("user", "I think you'd rather take the shortcut. Right?", "current")]
    engine = FakeEngine({"hint": "She still wants the scenic route.", "refs": ["T1", "T2"]})
    plan = run_plan(engine, messages=turns)
    packet = json.loads(engine.calls[0]["messages"][0].content)
    assert [(s["id"], s["role"], s["content"]) for s in packet["sources"]] == [
        ("T1", "assistant", turns[0].content), ("T2", "user", turns[1].content)]
    guidance = json.loads(plan.prompt_addendum().split("\n")[-1])
    assert guidance["refs"] == ["turn:earlier-choice", "turn:current"]
    assert "relationship_update" not in guidance

    attempted = {"hint": "", "relationship_update": "They always choose the scenic route.",
                 "refs": ["T1"]}
    assert run_plan(FakeEngine(attempted), messages=turns).failure_reason == "ungrounded_relationship_update"


def test_wire_schema_accepts_grounded_relationship_update_alongside_turn_guidance():
    schema = PlanPayload.model_json_schema()
    assert set(schema["properties"]) == {"hint", "relationship_update", "refs"}
    assert set(schema["required"]) == {"hint", "refs"}
    assert schema["additionalProperties"] is False
    assert "maxLength" not in schema["properties"]["hint"]
    assert schema["properties"]["refs"]["maxItems"] == 8
    engine = FakeEngine()
    run_plan(engine)
    packet_schema = json.loads(engine.calls[0]["messages"][0].content)["output_schema"]
    assert set(packet_schema["properties"]) == {"hint", "relationship_update", "refs"}
    assert "maxLength" not in packet_schema["properties"]["hint"]
    assert packet_schema["properties"]["refs"]["items"]["enum"] == ["T1"]
    assert packet_schema["properties"]["refs"]["uniqueItems"] is True


@pytest.mark.parametrize("finish_reason", ["length", "tool_calls", "content_filter", ""])
def test_parseable_guidance_is_rejected_when_generation_did_not_finish_normally(finish_reason):
    engine = FakeEngine(GenerationText(json.dumps(payload()), finish_reason=finish_reason))
    plan = run_plan(engine)
    assert plan.status == "invalid_or_unavailable"
    assert plan.failure_reason == "incomplete_output"
    assert plan.payload is None
    assert plan.prompt_addendum() == ""
    assert len(engine.calls) == 1


def test_completed_generation_text_is_accepted():
    plan = run_plan(FakeEngine(GenerationText(json.dumps(payload()), finish_reason="stop")))
    assert plan.status == "ready"
    assert plan.payload.model_dump() == {**payload(), "relationship_update": ""}


def test_short_handles_restore_exact_uuids_and_persona_is_never_evidence():
    turn_id = "3ea20bd0-00d5-4d2b-a03c-7d8d1a0bb653"
    memory_id = "153fbf4e-215b-4b68-899e-0b6ee80124de"
    messages = [ChatTurn("user", CURRENT, turn_id)]
    memory = RetrievedMemory("", raw_result={"memories": [{"id": memory_id, "memory": "Old coffee preference."}]})
    packet, mapping, omitted = build_packet(messages, memory, persona=PERSONA)
    assert mapping == {"T1": "turn:" + turn_id, "M1": "memory:" + memory_id}
    assert omitted == 0
    assert [source["id"] for source in packet["sources"]] == ["T1", "M1"]
    assert turn_id not in json.dumps(packet) and memory_id not in json.dumps(packet)
    assert packet["actor_context"] == PERSONA
    assert "actor_context" not in mapping
    assert "persona" not in packet and "persona" not in mapping
    plan = run_plan(FakeEngine({"hint": PRIVATE_HINT, "refs": ["T1", "M1"]}),
                    messages=messages, memory=memory)
    guidance = json.loads(plan.prompt_addendum().split("\n")[-1])
    assert guidance["refs"] == list(mapping.values())


def test_writer_receives_subjective_role_context_but_metadata_has_no_free_text_or_refs():
    plan = run_plan(FakeEngine())
    addendum = plan.prompt_addendum()
    assert PRIVATE_HINT in addendum
    assert "角色的模擬主觀狀態" in addendum
    assert "不是玩家的現實心理事實" in addendum
    assert "不把角色推測當作記憶證據" in addendum
    assert json.loads(addendum.split("\n")[-1]) == {"hint": PRIVATE_HINT, "refs": ["turn:current"]}
    assert plan.metadata() == {
        "method": "roleplay-event-appraisal-v5", "status": "ready", "has_guidance": True,
        "source_count": 1, "omitted_sources": 0, "failure_reason": None}
    encoded = json.dumps(plan.metadata())
    for private_text in (PRIVATE_HINT, CURRENT, "turn:current", "T1"):
        assert private_text not in encoded


def test_packet_limits_keep_complete_recent_suffix_and_bound_recalled_content():
    messages = [ChatTurn("user", "x" * 1000, str(i)) for i in range(20)]
    memory = RetrievedMemory("", raw_result={"memories": [
        {"id": str(i), "memory": "m" * 1000} for i in range(10)]})
    engine = FakeEngine(payload("T12"))
    plan = run_plan(engine, messages=messages, memory=memory, persona="p" * 5000)
    packet = json.loads(engine.calls[0]["messages"][0].content)
    turns = [s for s in packet["sources"] if s["id"].startswith("T")]
    memories = [s for s in packet["sources"] if s["id"].startswith("M")]
    assert [s["id"] for s in turns] == ["T" + str(i) for i in range(1, 13)]
    assert [plan.source_map[s["id"]] for s in turns] == ["turn:" + str(i) for i in range(8, 20)]
    assert len(turns) == 12 and sum(len(s["content"]) for s in turns) == 12000
    assert len(memories) == 8 and sum(len(s["content"]) for s in memories) == 8000
    assert "persona" not in packet
    assert packet["actor_context"] == "p" * 5000
    assert plan.omitted_sources == 10


def test_previous_role_state_is_context_not_a_new_fact_or_valid_reference():
    previous = {"kind": "subjective_role_state", "hint": "Still uneasy after the misunderstanding.",
                "last_real_exchange": {"user": "I did not mean to ignore you.", "assistant": "I see."}}
    engine = FakeEngine({"hint": "She relaxes after the explanation; respond with cautious warmth.", "refs": ["T1"]})
    plan = run_plan(engine, persona=PERSONA, previous_role_state=previous)
    packet = json.loads(engine.calls[0]["messages"][0].content)
    assert plan.status == "ready"
    assert packet["previous_role_state"] == previous
    assert packet["actor_context"] == PERSONA
    assert packet["output_schema"]["properties"]["refs"]["items"]["enum"] == ["T1"]
    assert [s["content"] for s in packet["sources"]] == [CURRENT]
    assert "Still uneasy" not in plan.prompt_addendum()
    assert "Still uneasy" not in json.dumps(plan.metadata())


@pytest.mark.parametrize("human", ["Look at this.", ""])
def test_generated_image_context_is_never_attributed_to_the_human(human):
    observation = "[用户发送的图片内容：A model thinks the person looks sad.]"
    augmented = human + "\n\n" + observation if human else observation
    turns = [ChatTurn("user", augmented, "image-turn", source_user_text=human),
             ChatTurn("assistant", "What would you like to do?", "reply"),
             ChatTurn("user", "Continue.", "next", source_user_text="Continue.")]
    packet, mapping, omitted = build_packet(turns, RetrievedMemory(""))
    assert packet["sources"] == [
        {"id": "T1", "role": "user", "content": human},
        {"id": "T2", "role": "model_generated_context", "content": observation},
        {"id": "T3", "role": "assistant", "content": "What would you like to do?"},
        {"id": "T4", "role": "user", "content": "Continue."}]
    assert mapping["T2"] == "turn:image-turn:generated-context"
    assert omitted == 0
    assert all("looks sad" not in s["content"] for s in packet["sources"] if s["role"] == "user")


def test_generated_context_and_human_input_share_existing_packet_budget():
    turn = ChatTurn("user", "model context" * 1001, "image", source_user_text="human")
    engine = FakeEngine()
    assert run_plan(engine, messages=[turn]).status == "invalid_or_unavailable"
    assert not engine.calls


def test_oversized_middle_turn_is_omitted_without_splicing_in_older_turns():
    messages = [ChatTurn("user", "Older, which must not be spliced in.", "old"),
                ChatTurn("assistant", "x" * 12001, "large"),
                ChatTurn("user", CURRENT, "current")]
    engine = FakeEngine()
    plan = run_plan(engine, messages=messages)
    packet = json.loads(engine.calls[0]["messages"][0].content)
    assert packet["sources"] == [{"id": "T1", "role": "user", "content": CURRENT}]
    assert plan.source_map == {"T1": "turn:current"}
    assert plan.omitted_sources == 2


@pytest.mark.parametrize(("messages", "reason"), [
    ([], "missing_current_turn"),
    ([ChatTurn("user", "x" * 12001, "current")], "current_turn_too_long"),
    ([ChatTurn("user", "one", "same"), ChatTurn("user", "two", "same")], "duplicate_source_identifier"),
])
def test_unrepresentable_or_duplicate_current_sources_fail_before_model_call(messages, reason):
    engine = FakeEngine()
    plan = run_plan(engine, messages=messages)
    assert plan.status == "invalid_or_unavailable"
    assert plan.metadata()["failure_reason"] == reason
    assert plan.omitted_sources == len(messages)
    assert not engine.calls


def test_legacy_memory_context_is_whole_or_omitted_and_can_be_referenced():
    engine = FakeEngine(payload("M1"))
    plan = run_plan(engine, memory=RetrievedMemory("Whole source"))
    assert plan.status == "ready"
    assert plan.source_map["M1"] == "memory:retrieved-context"
    assert "memory:retrieved-context" in plan.prompt_addendum()
    engine = FakeEngine()
    plan = run_plan(engine, memory=RetrievedMemory("x" * 8001))
    packet = json.loads(engine.calls[0]["messages"][0].content)
    assert all(s["role"] != "retrieved_context" for s in packet["sources"])
    assert plan.omitted_sources == 1


def test_duplicate_original_memory_ids_are_not_hidden_by_unique_short_handles():
    memory = RetrievedMemory("", raw_result={"memories": [
        {"id": "duplicate", "memory": "One report."},
        {"id": "duplicate", "memory": "A different report."}]})
    engine = FakeEngine()
    assert run_plan(engine, memory=memory).status == "invalid_or_unavailable"
    assert not engine.calls


@pytest.mark.parametrize("personal", [[], [{"id": "shared-id", "memory": "The user says they like tea."}]])
def test_tei_knowledge_has_document_provenance_not_player_biography(personal):
    metadata = {"kind": "tei_source_excerpt", "source_role": "source_document",
                "library_id": "tei", "chunk_id": "c-1",
                "source": {"document_id": "scenario-1", "record_ids": ["r1", "r2"],
                           "record_count": 2, "locators": ["LARGE_AUDIT_ONLY_LOCATOR"]}}
    memory = RetrievedMemory("Combined rendered context must not be copied again.", raw_result={
        "backend": "sennmem", "memories": personal,
        "knowledge": [{"id": "shared-id", "memory": "Arona waits in the classroom.", "metadata": metadata}]})
    packet, mapping, omitted = build_packet([ChatTurn("user", "Where is Arona?", "ask")], memory)
    documents = [row for row in packet["sources"] if row["role"] == "source_document"]
    assert len(documents) == 1 and documents[0]["source"] == {
        "kind": "tei_source_excerpt", "library_id": "tei", "document_id": "scenario-1",
        "first_record_id": "r1", "last_record_id": "r2", "record_count": 2}
    assert "LARGE_AUDIT_ONLY_LOCATOR" not in json.dumps(packet)
    assert memory.raw_result["knowledge"][0]["metadata"] == metadata
    assert documents[0]["content"] == "Arona waits in the classroom."
    assert mapping[documents[0]["id"]] == "knowledge:shared-id"
    assert len([row for row in packet["sources"] if row["role"] == "recalled_user_statement"]) == len(personal)
    assert len(packet["sources"]) == 2 + len(personal)
    assert omitted == 0


class WaitingEngine:
    progress_streaming = True

    def __init__(self):
        self.entered = asyncio.Event()
        self.cancelled = False

    async def generate_response(self, **kwargs):
        self.entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


class CancellationSuppressingEngine(WaitingEngine):
    async def generate_response(self, **kwargs):
        self.entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            self.cancelled = True
            return json.dumps(payload())


@pytest.mark.parametrize("kind", ["first_output_timeout", "idle_timeout"])
def test_progress_transport_timeout_is_classified_without_exposing_provider_text(kind):
    class ProgressTimeout(TimeoutError):
        pass
    failure = ProgressTimeout("api_key=SECRET_PROVIDER_VALUE")
    failure.kind = kind
    engine = FakeEngine(failure)
    plan = run_plan(engine)
    assert plan.status == "timeout"
    assert plan.failure_reason == kind
    assert plan.prompt_addendum() == ""
    assert "SECRET_PROVIDER_VALUE" not in json.dumps(plan.metadata())
    assert len(engine.calls) == 1


def test_unrecognized_timeout_kind_cannot_inject_private_metadata():
    failure = TimeoutError("PRIVATE_PROVIDER_ERROR")
    failure.kind = "PRIVATE_PROVIDER_ERROR"
    plan = run_plan(FakeEngine(failure))
    assert plan.status == "timeout"
    assert plan.failure_reason == "timeout"
    assert "PRIVATE_PROVIDER_ERROR" not in json.dumps(plan.metadata())


def test_external_cancellation_propagates_instead_of_turning_into_fallback():
    async def check():
        engine = WaitingEngine()
        task = asyncio.create_task(SocialReasoner(engine).plan(
            messages=[ChatTurn("user", CURRENT, "current")], memory=RetrievedMemory("")))
        await engine.entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert engine.cancelled
    asyncio.run(check())


def test_progressing_generation_can_finish_after_old_twenty_second_cutoff():
    async def check():
        class ProgressingEngine(FakeEngine):
            async def generate_response(self, **kwargs):
                self.calls.append(kwargs)
                assert "deadline_seconds" not in kwargs
                self.progress_count = 0
                started = asyncio.get_running_loop().time()
                while asyncio.get_running_loop().time() - started < 20.2:
                    await asyncio.sleep(0.1)
                    self.progress_count += 1
                return json.dumps(payload())
        engine = ProgressingEngine()
        started = asyncio.get_running_loop().time()
        # Test watchdog only; the reasoner must not impose a total deadline.
        plan = await asyncio.wait_for(SocialReasoner(engine).plan(
            messages=[ChatTurn("user", CURRENT, "current")], memory=RetrievedMemory("")), timeout=30)
        assert asyncio.get_running_loop().time() - started > 20
        assert plan.status == "ready"
        assert engine.progress_count > 1
        assert len(engine.calls) == 1
    asyncio.run(check())


def test_provider_cannot_swallow_external_task_cancellation():
    async def check():
        engine = CancellationSuppressingEngine()
        task = asyncio.create_task(SocialReasoner(engine).plan(
            messages=[ChatTurn("user", CURRENT, "current")], memory=RetrievedMemory("")))
        await engine.entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert engine.cancelled
    asyncio.run(check())


@pytest.mark.parametrize("streaming", [None, False, 1, "true"])
def test_reasoner_rejects_non_progress_aware_engine(streaming):
    engine = FakeEngine()
    engine.progress_streaming = streaming
    with pytest.raises(ValueError):
        SocialReasoner(engine)
