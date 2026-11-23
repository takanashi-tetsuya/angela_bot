"""Prepare the writer context, select its model and record each generation attempt."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any
import asyncio
from dataclasses import dataclass
from time import perf_counter

from services.core.chatbot import evidence
from services.core.chatbot.call_options import accepts_keyword
from services.core.chatbot.conversation import ChatTurn
from services.core.chatbot.final_answer_gate import GENERATION_FAILURE_REPLY
from services.core.chatbot.prompts import CACHED_RECALL_ADDENDUM, CREATIVE_DETAIL_ADDENDUM, FINAL_PERSONA_ADDENDUM, UNRESOLVED_RECALL_ADDENDUM
from services.core.chatbot.reply import require_live_task
from services.core.chatbot.role_guidance import RoleGuidance
from services.core.chatbot.trace.live import emit
from services.core.chatbot.turn import RecalledTurn
from services.core.chatbot.utils.logger import setup_logger
from services.core.chatbot.web_answer import MENTION_PROMPT, SEARCH_PROMPT, WebEvidence

if TYPE_CHECKING:
    from services.core.chatbot.chat_service import ConversationCoordinator


logger = setup_logger(__name__)


@dataclass(slots=True)
class WriterRequest:
    engine: Any
    options: dict[str, Any]
    stage: str
    cached: bool
    mentioned: WebEvidence | None


async def prepare_writer(host: ConversationCoordinator, turn: RecalledTurn, role: RoleGuidance) -> WriterRequest:
    route, query, memory = turn.plan.route, turn.plan.retrieval_question, turn.memory
    identity, clean_text, messages = turn.request.identity, turn.request.text, turn.messages
    web_evidence, mentioned_web_lookup = turn.request.web, turn.request.mentioned_web
    public_group_context = turn.request.public_group_context
    prompt_context = host._creative_memory_context(memory, query) if route.creative else memory.context
    prompt = host.system_prompt_factory(prompt_context)
    for guidance in (role.previous, role.current):
        if guidance:
            prompt += "\n\n" + guidance
    route_addendum = host._route_prompt_addendum(route).strip()
    if route_addendum:
        prompt += "\n\n" + route_addendum
    if route.creative:
        prompt += "\n\n" + CREATIVE_DETAIL_ADDENDUM.strip()
    cached_recall = evidence.all_recalled_domains_cached(memory, route)
    unresolved_recall = evidence.all_recalled_domains_unresolved(
        memory, route
    )
    deep_escalated = any(
        isinstance(part, dict)
        and isinstance(part.get("retrieval_escalation"), dict)
        and part["retrieval_escalation"].get("triggered") is True
        for part in (memory.raw_result.get("domains") or {}).values()
    )
    if route.intensity == "standard" and cached_recall:
        prompt += "\n\n" + CACHED_RECALL_ADDENDUM.strip()
    elif (route.intensity == "standard" or deep_escalated) and unresolved_recall:
        prompt += "\n\n" + UNRESOLVED_RECALL_ADDENDUM.strip()
    emit(
        "route", "回答路由狀態",
        data={"cached_recall": cached_recall,
              "unresolved_recall": unresolved_recall,
              "depth_escalated": deep_escalated,
              "creative": route.creative,
              "memory_context": prompt_context},
    )
    # Candidate construction is local (see derive_evidence_bridge_candidate).
    # The chat model only receives the conversational task and readable
    # memory; it is not asked to emit a hidden JSON memory footer.
    if host.private_memory_guard is not None:
        guard_addendum = host.private_memory_guard.prompt_addendum(
            clean_text, memory, route
        ).strip()
        if guard_addendum:
            prompt += "\n\n" + guard_addendum
    local_cached_reply = (
        evidence.association_capsule_reply(memory)
        if cached_recall and route.knowledge and not route.creative
        else ""
    )
    if local_cached_reply:
        # The audited capsule limits what the writer may say; it is not
        # the user-facing reply, because the persona is chosen at runtime.
        prompt += (
            "\n\n【已審核關聯摘要】\n"
            + local_cached_reply.removeprefix("老师，")
        )
    prompt += "\n\n" + FINAL_PERSONA_ADDENDUM
    active_chat_engine = (
        host.fast_chat_engine
        if host.fast_chat_engine is not None
        and host._prefer_fast_writer(
            route, cached_recall=cached_recall,
            deep_escalated=deep_escalated,
        )
        else host.chat_engine
    )
    producer_stage = (
        "writer_fast" if active_chat_engine is host.fast_chat_engine
        else "writer_main"
    )
    generate = active_chat_engine.generate_response
    writer_messages = messages
    lookup_wait_started = perf_counter()
    mentioned_evidence = await mentioned_web_lookup if mentioned_web_lookup is not None else None
    lookup_wait_seconds = perf_counter() - lookup_wait_started
    if web_evidence is not None:
        prompt += "\n\n" + SEARCH_PROMPT
        writer_messages = [ChatTurn("user", web_evidence.writer_message())]
    elif public_group_context:
        # Supply room-local context only to this answer, never as the user's own memory or history.
        shared = ChatTurn("user", "以下是此群組先前公開可見的對話摘錄，僅供理解最新訊息。\n" + public_group_context)
        writer_messages = [*messages[:-1], shared, messages[-1]]
    if mentioned_evidence is not None:
        # Keep external data out of the trusted persona, history, social
        # planner and memory. The actual user turn remains the final turn.
        prompt += "\n\n" + MENTION_PROMPT
        supplement = ChatTurn("user", "public_search\n" + mentioned_evidence.writer_message())
        writer_messages = [*writer_messages[:-1], supplement, writer_messages[-1]]
    generation_kwargs: dict[str, Any] = {
        "messages": writer_messages,
        "system_prompt": prompt,
    }
    if accepts_keyword(generate, "task_context"):
        generation_kwargs["task_context"] = (
            f"{identity.key}:chat-fast"
            if active_chat_engine is host.fast_chat_engine
            else f"{identity.key}:chat"
        )
    if (
        host.generation_options_factory is not None
        and accepts_keyword(generate, "request_options")
    ):
        configured_options = host.generation_options_factory(identity)
        if hasattr(configured_options, "model_dump"):
            configured_options = configured_options.model_dump(
                exclude_none=True
            )
        generation_kwargs["request_options"] = configured_options
    if cached_recall and accepts_keyword(
        generate, "request_options"
    ):
        compact_options = dict(
            generation_kwargs.get("request_options") or {}
        )
        compact_options["max_tokens"] = min(
            140, int(compact_options.get("max_tokens", 140))
        )
        temperature_limit = 0.2
        compact_options["temperature"] = min(
            temperature_limit,
            float(compact_options.get("temperature", temperature_limit)),
        )
        generation_kwargs["request_options"] = compact_options
    emit(
        "generation", "選擇回答來源", status="started",
        data={"stage": producer_stage,
              "local_cached_reply": bool(local_cached_reply),
              "request_options": generation_kwargs.get("request_options"),
              "deadline_seconds": None},
    )

    turn.timings["web_lookup_wait_seconds"] = round(lookup_wait_seconds, 6)
    return WriterRequest(active_chat_engine, generation_kwargs, producer_stage, cached_recall, mentioned_evidence)


async def generate_attempt(
    call: Any,
    kwargs: dict[str, Any],
    attempts: list[dict[str, Any]],
    stage: str,
) -> str:
    bounded_kwargs = dict(kwargs)
    if accepts_keyword(call, "attempt_sink"):
        bounded_kwargs["attempt_sink"] = attempts
    attempt: dict[str, Any] = {
        "stage": stage, "status": "started", "model": "",
        "finish_reason": "unknown", "usage": None,
        "request": {
            "messages": [
                {"role": turn.role, "content": turn.content}
                for turn in bounded_kwargs.get("messages", [])
            ],
            "system_prompt": bounded_kwargs.get("system_prompt", ""),
            "request_options": bounded_kwargs.get("request_options"),
        },
    }
    attempts.append(attempt)
    emit(
        "generation", "回答生成嘗試", status="started",
        data={"stage": stage, "timeout_seconds": None},
    )
    try:
        result = await call(**bounded_kwargs)
        require_live_task()
    except BaseException as exc:
        attempt.update(status="cancelled" if isinstance(exc, (asyncio.CancelledError, TimeoutError))
                       else "error", error=type(exc).__name__)
        emit("generation", "回答生成失敗", status=attempt["status"],
             data={"stage": stage, "error": type(exc).__name__})
        raise
    attempt.update(status="completed", response=str(result),
                   model=str(getattr(result, "model", "") or ""),
                   finish_reason=str(getattr(result, "finish_reason", "") or "unknown"),
                   usage=getattr(result, "usage", None))
    emit(
        "generation", "回答生成完成", status="completed",
        data={"stage": stage,
              "model": attempt["model"],
              "finish_reason": attempt["finish_reason"],
              "usage": attempt["usage"],
              "response": attempt["response"]},
    )
    return result


async def generate_reply(host: ConversationCoordinator, turn: RecalledTurn,
                         writer: WriterRequest, role: RoleGuidance) -> tuple[str, dict[str, Any]]:
    active_chat_engine, generation_kwargs, producer_stage = writer.engine, writer.options, writer.stage
    generate = active_chat_engine.generate_response
    identity, social_metadata = turn.request.identity, role.metadata
    writer_attempts: list[dict[str, Any]] = []


    try:
        raw_reply = await generate_attempt(
            generate,
            generation_kwargs,
            writer_attempts,
            producer_stage,
        )
    except Exception as exc:
        if active_chat_engine is not host.fast_chat_engine:
            emit("fallback", "主要回答失敗，改用本地短答", status="started",
                 data={"error": type(exc).__name__})
            logger.warning(
                "main chat generation failed; returning local bounded reply: %s",
                exc,
            )
            raw_reply = host._persona_fallback_reply(
                evidence.generation_failure_reply(exc)
            )
            producer_stage = "deadline_fallback"
        else:
            emit("fallback", "快速回答失敗，改用主要模型", status="started",
                 data={"error": type(exc).__name__})
            logger.warning(
                "fast chat generation failed; using main model: %s", exc
            )
            fallback_generate = host.chat_engine.generate_response
            fallback_kwargs = dict(generation_kwargs)
            if accepts_keyword(fallback_generate, "task_context"):
                fallback_kwargs["task_context"] = (
                    f"{identity.key}:chat-fallback"
                )
            try:
                raw_reply = await generate_attempt(
                    fallback_generate,
                    fallback_kwargs,
                    writer_attempts,
                    "writer_main_fallback",
                )
                producer_stage = "writer_main_fallback"
            except Exception as fallback_exc:
                emit("fallback", "主要模型也失敗，改用本地短答", status="started",
                     data={"error": type(fallback_exc).__name__})
                logger.warning(
                    "fallback chat generation failed; returning local bounded reply: %s",
                    fallback_exc,
                )
                raw_reply = host._persona_fallback_reply(
                    evidence.generation_failure_reply(fallback_exc)
                )
                producer_stage = "deadline_fallback"
    generation_metadata = {
        "model": str(getattr(raw_reply, "model", "") or ""),
        "finish_reason": str(getattr(raw_reply, "finish_reason", "") or ""),
        "usage": getattr(raw_reply, "usage", None),
        "producer_stage": producer_stage,
        "social_reasoning": social_metadata,
    }
    generation_metadata["attempts"] = writer_attempts or [dict(generation_metadata)]
    if (
        (generation_metadata["finish_reason"] and generation_metadata["finish_reason"] != "stop")
        or (
            host.final_answer_gate is not None
            and producer_stage.startswith("writer")
            and generation_metadata["finish_reason"] != "stop"
        )
    ):
        emit("fallback", "回答非正常停止，改用有界回覆", status="started",
             data={"finish_reason": generation_metadata["finish_reason"] or "unknown"})
        logger.warning(
            "chat completion ended with %s; returning bounded unverified reply",
            generation_metadata["finish_reason"] or "unknown",
        )
        generation_metadata["source_finish_reason"] = generation_metadata["finish_reason"] or "unknown"
        raw_reply = host._persona_fallback_reply(GENERATION_FAILURE_REPLY)
        generation_metadata["downgraded_due_to_finish_reason"] = True
        generation_metadata.update(
            model="", finish_reason="local", usage=None,
            producer_stage="incomplete_generation_fallback",
        )
    return str(raw_reply), generation_metadata
