"""Review the draft against its retrieved evidence and validate the text approved for delivery."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any
import hashlib
from time import perf_counter
from dataclasses import dataclass
from packages.protocol.contracts.memory import SOURCE_LEDGER_BACKENDS, uses_source_ledger

from services.core.chatbot import evidence
from services.core.chatbot.answer_consolidator import (ConsolidationDecision, derive_evidence_bridge_candidate,
    derive_contextual_recall_candidates, derive_contextual_utility_observations, split_inline_memory_response)
from services.core.chatbot.final_answer_gate import FinalGateResult, SAFE_REPLY
from services.core.chatbot.conversation import render_history_messages
from services.core.chatbot.memory_guard import GuardResult
from services.core.chatbot.persona import get_reply_language
from services.core.chatbot.prompts import knowledge_consolidation_query
from services.core.chatbot.reply_notices import PRIVATE_GUARD_FAILURE
from services.core.chatbot.trace.live import emit
from services.core.chatbot.turn import RecalledTurn
from services.core.chatbot.utils.logger import setup_logger
from services.core.chatbot.writer import WriterRequest

if TYPE_CHECKING:
    from services.core.chatbot.chat_service import ConversationCoordinator


logger = setup_logger(__name__)


@dataclass(slots=True)
class ReviewedReply:
    text: str
    consolidation: dict[str, Any]
    guard: dict[str, Any]
    completed_writer_reply: bool


def ground_draft(host: ConversationCoordinator, turn: RecalledTurn, writer: WriterRequest,
                 raw_reply: str, generation_metadata: dict[str, Any]) -> tuple[ReviewedReply, str | None]:
    route, query, memory = turn.plan.route, turn.plan.retrieval_question, turn.memory
    web_evidence, mentioned_evidence = turn.request.web, writer.mentioned
    cached_recall = writer.cached
    sourced_draft = None
    if uses_source_ledger(host.memory_system) or memory.raw_result.get("backend") in SOURCE_LEDGER_BACKENDS:
        # These providers learn from the original human turn. Literal reply
        # text, including tagged content, belongs to the conversation.
        reply = str(raw_reply)
        consolidation = ConsolidationDecision().as_dict()
    else:
        reply, consolidation = split_inline_memory_response(
            raw_reply, memory.raw_result
        )
    supplied_evidence = web_evidence or mentioned_evidence
    if supplied_evidence is not None:
        writer_draft = reply
        reply, verified_citations = supplied_evidence.render(
            reply, completed=generation_metadata["producer_stage"].startswith("writer")
            and generation_metadata["finish_reason"] == "stop", optional=mentioned_evidence is not None)
        generation_metadata["web_search"] = "mentioned_terms" if mentioned_evidence is not None else "explicit"
        generation_metadata["web_citations_verified"] = verified_citations
        if not verified_citations and (web_evidence is not None or reply != writer_draft):
            generation_metadata.update(model="", finish_reason="local", usage=None,
                                       producer_stage="web_mention_fallback" if mentioned_evidence is not None
                                       else "web_results_fallback")
        sourced_draft = reply
    emit("generation", "回答草稿", status="completed",
         data={"text": reply, "producer_stage": generation_metadata["producer_stage"]})
    if evidence.evidence_bridge_boundary_violation(
        reply, memory
    ):
        capsule_reply = evidence.association_capsule_reply(memory)
        if capsule_reply:
            safe_reply = host._persona_fallback_reply(SAFE_REPLY)
            emit("fallback", "關聯因果邊界替換", status="started",
                 data={"replacement": safe_reply})
            logger.warning(
                "cached evidence bridge answer upgraded correlation to causation; "
                "using bounded persona-addressed reply"
            )
            reply = safe_reply
            generation_metadata.update(
                model="", finish_reason="local", usage=None,
                producer_stage="bridge_safe_replacement",
            )
            generation_metadata["attempts"].append({
                "model": "", "finish_reason": "local", "usage": None,
                "producer_stage": "bridge_safe_replacement",
            })
            consolidation = {
                "knowledge_candidates": [],
                "private_candidates": [],
                "rejected_claims": [
                    {
                        "claim": "assistant draft",
                        "reason": "evidence bridge causal boundary violation",
                    }
                ],
                "knowledge_query": "",
            }
    if (
        route.knowledge
        and route.knowledge_write_policy != "none"
        and not cached_recall
        and not consolidation.get("knowledge_candidates")
    ):
        bridge = derive_evidence_bridge_candidate(query, memory.raw_result)
        if bridge is not None:
            consolidation["knowledge_candidates"] = [bridge]
            consolidation["knowledge_query"] = knowledge_consolidation_query(
                [
                    {
                        "candidate_inference": bridge["claim"],
                        "foreground_premise_episode_ids": bridge[
                            "premise_episode_ids"
                        ],
                        "inference_type": bridge["inference_type"],
                        "confidence": bridge["confidence"],
                    }
                ]
            )
    if not route.user:
        # A story answer is still journaled as dialogue, but the model may
        # not label canonical restatements as newly created private events
        # in the claim-level decision.
        consolidation["private_candidates"] = []
    if route.creative and not consolidation.get("private_candidates"):
        # The entire newly invented scene is private by route.  This local
        # fallback needs no second model call and can never authorize a
        # shared-lore write because it creates no knowledge candidate.
        consolidation["private_candidates"] = [
            {
                "claim": reply[:700],
                "reason": "creative turn is private by routing policy",
            }
        ]
    completed = generation_metadata["producer_stage"].startswith("writer_") and bool(reply.strip())
    return ReviewedReply(reply, consolidation, {}, completed), sourced_draft


async def check_private_memory(host: ConversationCoordinator, turn: RecalledTurn, prompt: str,
                               result: ReviewedReply, generation_metadata: dict[str, Any]) -> None:
    identity, clean_text, messages = turn.request.identity, turn.request.text, turn.messages[-20:]
    route, memory = turn.plan.route, turn.memory
    reply = result.text
    guard_attempts: list[dict[str, Any]] = []
    if not host.private_memory_guard.applies(clean_text, route):
        emit("route", "私人記憶審核略過", status="skipped")
        guarded = GuardResult(text=reply)
    else:
        emit("route", "私人記憶審核", status="started")
        try:
            guarded = await host.private_memory_guard.enforce(
                question=clean_text,
                draft=reply,
                memory=memory,
                route=route,
                messages=[*render_history_messages(messages[:-1], messages[:-1]),
                          messages[-1].as_current_message()],
                system_prompt=prompt,
                task_context=f"{identity.key}:chat",
                attempt_sink=guard_attempts,
            )
        except Exception as exc:
            emit("fallback", "私人記憶審核未完成", status="error",
                 data={"error": type(exc).__name__})
            logger.warning("private memory audit did not complete: %s", exc)
            next_stage = (
                "private_audit_2" if guard_attempts and guard_attempts[-1].get("stage") == "private_rewrite"
                else "private_rewrite" if guard_attempts and guard_attempts[-1].get("stage") == "private_audit"
                else "private_audit_1"
            )
            guard_attempts.append({
                "stage": next_stage, "finish_reason": "cancelled"
                if isinstance(exc, TimeoutError) else "error",
                "model": "", "usage": None, "usage_status": "unknown",
            })
            safe_text = PRIVATE_GUARD_FAILURE
            guarded = GuardResult(
                text=safe_text, applied=True, rewritten=True,
                emergency_fallback=True,
                generation_attempts=guard_attempts,
                audits=[{"passed": False, "violations": [
                    f"审计未完成：{type(exc).__name__}"]}],
                final_generation_metadata={
                    "stage": "private_guard_timeout_fallback", "model": "",
                    "finish_reason": "local", "usage": None,
                    "text_sha256": hashlib.sha256(safe_text.encode("utf-8")).hexdigest(),
                },
            )
    reply = guarded.text
    result.guard = guarded.as_dict()
    emit(
        "route", "私人記憶審核結果", status="completed",
        data={"applied": guarded.applied,
              "rewritten": guarded.rewritten,
              "emergency_fallback": guarded.emergency_fallback,
              "text": reply},
    )
    generation_metadata["attempts"].extend(guarded.generation_attempts)
    if guarded.applied and not guarded.emergency_fallback:
        approved_hash = guarded.approved_text_sha256
        if approved_hash != hashlib.sha256(reply.encode("utf-8")).hexdigest():
            raise ValueError("private audit approval does not match final text")
        generation_metadata["approved_text_sha256"] = approved_hash
    if guarded.rewritten or guarded.emergency_fallback:
        final_generation = guarded.final_generation_metadata
        generation_metadata.update(
            model=final_generation.get("model", ""),
            finish_reason=final_generation.get("finish_reason", ""),
            usage=final_generation.get("usage"),
            producer_stage=final_generation.get("stage", "private_guard"),
        )
        # Candidates described the discarded draft, not the visible
        # answer, so none may become durable memory.
        result.consolidation = {
            "knowledge_candidates": [],
            "private_candidates": [],
            "rejected_claims": [
                {
                    "claim": "assistant draft",
                    "reason": "private-memory guard replaced the draft",
                }
            ],
            "knowledge_query": "",
        }
    result.text = reply


async def check_final_answer(host: ConversationCoordinator, turn: RecalledTurn, result: ReviewedReply,
                             generation_metadata: dict[str, Any]) -> None:
    identity, clean_text, messages = turn.request.identity, turn.request.text, turn.messages[-20:]
    route, query, memory = turn.plan.route, turn.plan.retrieval_question, turn.memory
    reply = result.text
    emit("route", "最終答案審核", status="started", data={"draft": reply})
    final_attempts: list[dict[str, Any]] = []
    try:
        language = get_reply_language()
        language_options = {"output_language": language} if language else {}
        final_result = await host.final_answer_gate.enforce(
            question=clean_text,
            draft=reply,
            memory=memory,
            route=route,
            task_context=f"{identity.key}:chat",
            resolved_question=query,
            history_turns=[
                {"id": index + 1, "role": turn.role,
                 "content": turn.content, "timestamp": turn.history_timestamp}
                for index, turn in enumerate(messages[:-1])
            ],
            persona_identity=(
                host.persona_prompt_factory()
                if host.persona_prompt_factory is not None else ""
            ),
            persona_fallback_address=(
                host.persona_fallback_address_factory()
                if host.persona_fallback_address_factory is not None else ""
            ),
            attempts_sink=final_attempts,
            **language_options,
            history_scope="\n".join(
                f"{turn.role}: {turn.content}" for turn in messages
            ),
        )
    except Exception as exc:
        emit("fallback", "最終答案審核未完成", status="error",
             data={"error": type(exc).__name__})
        logger.warning("final answer gate did not complete: %s", exc)
        for attempt in final_attempts:
            if attempt.get("status") == "started":
                attempt.update(status="cancelled" if isinstance(exc, TimeoutError)
                               else "error", error=type(exc).__name__)
        final_result = FinalGateResult(
            text=host._persona_fallback_reply(SAFE_REPLY),
            state="error",
            draft_sha256=hashlib.sha256(reply.encode("utf-8")).hexdigest(),
            generation_attempts=final_attempts,
            reason=type(exc).__name__,
        )
    previous_reply = reply
    reply = final_result.text
    emit(
        "route", "最終答案審核結果",
        status="completed" if final_result.state == "approved" else "info",
        data={"state": final_result.state,
              "reason": final_result.reason,
              "changed": reply != previous_reply,
              "text": reply},
    )
    result.guard["final_gate"] = final_result.as_dict()
    generation_metadata["attempts"].extend(final_result.generation_attempts)
    generation_metadata["final_gate_state"] = final_result.state
    if final_result.state == "approved":
        approved_hash = final_result.approved_text_sha256
        if approved_hash != hashlib.sha256(reply.encode("utf-8")).hexdigest():
            raise ValueError("final gate approval does not match final text")
        generation_metadata["approved_text_sha256"] = approved_hash
        generation_metadata["approval_context_sha256"] = (
            final_result.approval_context_sha256
        )
    else:
        generation_metadata.pop("approved_text_sha256", None)
    if reply != previous_reply:
        result.consolidation = {
            "knowledge_candidates": [],
            "private_candidates": [],
            "rejected_claims": [{
                "claim": "assistant draft",
                "reason": "final answer gate replaced the draft",
            }],
            "knowledge_query": "",
        }
        generation_metadata.update(
            model="", finish_reason="local" if final_result.state != "approved" else "stop",
            usage=None, producer_stage="final_answer_gate",
        )
    result.text = reply


def add_reviewed_candidates(turn: RecalledTurn, result: ReviewedReply) -> None:
    route, query, memory = turn.plan.route, turn.plan.retrieval_question, turn.memory
    # Contextual candidates are derived only after the visible answer has
    # survived the guard.  They contain IDs and query references, never
    # model-written claims; creative turns and guard rewrites therefore
    # cannot contaminate shared lore.
    if (
        route.knowledge
        and route.knowledge_write_policy != "none"
        and not route.creative
        and not result.guard.get("rewritten")
        and not result.guard.get("emergency_fallback")
    ):
        contextual_candidates = derive_contextual_recall_candidates(
            query,
            memory.raw_result,
        )
        contextual_observations = derive_contextual_utility_observations(
            memory.raw_result,
            query_hash=hashlib.sha256(
                " ".join(query.casefold().split()).encode("utf-8")
            ).hexdigest(),
        )
        if contextual_candidates:
            result.consolidation["contextual_candidates"] = contextual_candidates
        if contextual_observations:
            result.consolidation["contextual_observations"] = contextual_observations


async def review_reply(host: ConversationCoordinator, turn: RecalledTurn, writer: WriterRequest,
                       raw_reply: str, generation_metadata: dict[str, Any]) -> ReviewedReply:
    guard_started = perf_counter()
    if generation_metadata.get("silent_end"):
        result, sourced_draft = ReviewedReply("", ConsolidationDecision().as_dict(), {}, False), None
    else:
        result, sourced_draft = ground_draft(host, turn, writer, raw_reply, generation_metadata)
        emit("route", "回答審核路徑",
             data={"private_guard_enabled": host.private_memory_guard is not None,
                   "final_gate_enabled": host.final_answer_gate is not None})
        if host.private_memory_guard is not None:
            await check_private_memory(host, turn, writer.options["system_prompt"], result, generation_metadata)
        if host.final_answer_gate is not None:
            await check_final_answer(host, turn, result, generation_metadata)
    web = turn.request.web or writer.mentioned
    if web is not None and result.text != sourced_draft:
        web.check_reviewed_links(result.text)
    if not generation_metadata.get("silent_end"):
        add_reviewed_candidates(turn, result)
    approval_block = generation_metadata.get("sandbox_approval_block")
    if isinstance(approval_block, str) and approval_block.strip():
        result.text = (result.text.rstrip() + "\n\n" if result.text.strip() else "") + approval_block.strip()
    generation_metadata["final_text_sha256"] = hashlib.sha256(result.text.encode("utf-8")).hexdigest()
    emit("generation", "待送出的最終文字", status="completed",
         data={"text": result.text, "producer_stage": generation_metadata["producer_stage"],
               "finish_reason": generation_metadata["finish_reason"],
               "memory_consolidation": {key: len(result.consolidation.get(key) or []) for key in (
                   "knowledge_candidates", "private_candidates", "contextual_candidates", "rejected_claims")}})
    turn.timings["memory_guard_seconds"] = round(perf_counter() - guard_started, 6)
    return result
