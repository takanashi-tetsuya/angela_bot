"""Translate a turn into scoped memory queries and retain its original delivery identity."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any
from time import perf_counter, time
from uuid import uuid4

from services.core.chatbot.call_options import accepts_keyword
from services.core.chatbot.conversation import ChatTurn, parse_recorded_at
from services.core.chatbot.reply import require_live_task
from services.core.chatbot.request_planning import PlannedChatRequest, fallback_retrieval_question
from services.core.chatbot.trace.live import active, emit
from services.core.chatbot.turn import IncomingTurn, RecalledTurn
from packages.protocol.contracts.delivery import exchange_turn_id
from packages.protocol.contracts.memory import MemoryRoute, RetrievedMemory


if TYPE_CHECKING:
    from services.core.chatbot.chat_service import ConversationCoordinator


async def plan_request(host: ConversationCoordinator, request: IncomingTurn) -> PlannedChatRequest:
    identity, clean_text, session_key = request.identity, request.text, request.session_key
    web_evidence, turn_needs = request.web, request.needs
    emit("route", "查詢規劃", status="started",
         data={"question": clean_text, "conversation_key": session_key})
    try:
        if web_evidence is not None:
            planned_request = PlannedChatRequest(
                route=MemoryRoute(False, False, False, "web_search", intensity="light",
                                  knowledge_write_policy="none"),
                retrieval_question=web_evidence.query, planner="explicit_web_search",
            )
        elif turn_needs is not None and not turn_needs.recall:
            planned_request = PlannedChatRequest(
                route=MemoryRoute(False, False, False, "conversation", intensity="light",
                                  knowledge_write_policy="none"),
                retrieval_question=clean_text, planner="conversation",
            )
        else:
            planned_request = await host.request_planner.plan(
                identity=identity,
                current_message=clean_text,
                conversation_key=session_key,
                **({"memory_scope": turn_needs.memory_scope} if turn_needs is not None
                   and accepts_keyword(host.request_planner.plan, "memory_scope") else {}),
            )
    except TimeoutError:
        emit("fallback", "規劃逾時，使用本地路由", status="started")
        fallback_route = host.route(clean_text)
        planned_request = PlannedChatRequest(
            route=fallback_route,
            retrieval_question=fallback_retrieval_question(
                host.sessions.get_for(identity, session_key), clean_text, fallback_route
            ),
            planner="deadline_fallback",
            error="planning deadline exhausted",
        )
    return planned_request


async def prepare_turn(host: ConversationCoordinator, request: IncomingTurn) -> RecalledTurn:
    received_at = time()
    clock = getattr(host.memory_system, "recorded_at", None)
    recorded_at = clock() if clock is not None else None
    authorize = getattr(host.memory_system, "authorize_knowledge_bases", None)
    if request.knowledge_bases is not None and authorize is not None:
        authorize(request.identity, request.knowledge_bases)
    started = perf_counter()
    planned_request = await plan_request(host, request)
    planning_seconds = perf_counter() - started
    route, query = planned_request.route, planned_request.retrieval_question
    if active():
        emit("route", "規劃結果", status="completed", data=planned_request.trace())
    messages = [] if request.web is not None else host.sessions.get_for(request.identity, request.session_key)
    clarification_of = None
    if not request.public_group_context:
        previous = getattr(host.memory_system, "previous_exchange", None)
        if previous is not None:
            clarification_of = previous(messages, request.source_text)
    delivery_id = uuid4().hex
    messages.append(ChatTurn("user", request.text, exchange_turn_id(delivery_id, "user"),
                             source_user_text=request.source_text, added_at=received_at,
                             recorded_at=parse_recorded_at(recorded_at)))
    retrieval_started = perf_counter()
    recall = host.memory_system.recall
    options = {
        "original_question": request.text,
        "conversation_messages": tuple(
            {"id": turn.message_id, "role": turn.role, "content": turn.content, "sequence": index}
            for index, turn in enumerate(messages[-32:])
        ),
        "session_id": request.session_key,
        "allowed_scopes": request.allowed_scopes,
        "knowledge_bases": request.knowledge_bases,
        "deadline_budget": None,
        "domain_requests": planned_request.domain_requests,
    }
    if planned_request.semantic_vector is not None:
        options["query_embeddings_override"] = {query: planned_request.semantic_vector}
    recall_kwargs = {name: value for name, value in options.items() if accepts_keyword(recall, name)}
    recall_kwargs["route"] = route
    emit(
        "retrieval", "記憶召回", status="started",
        data={"question": query, "intensity": route.intensity,
              "domains": list(planned_request.domain_requests),
              "semantic_vector_reused": planned_request.semantic_vector is not None},
    )
    if request.web is not None or (request.needs is not None and not request.needs.recall):
        memory = RetrievedMemory("", {})
    else:
        try:
            memory = await recall(request.identity, query, **recall_kwargs)
        except (FileNotFoundError, ConnectionError, TimeoutError) as exc:
            if not request.voice_turn:
                raise
            # The spoken exchange can still use its own delivered session history.
            # Authorization failures and cancellation retain their usual semantics.
            memory = RetrievedMemory("", {}, error=type(exc).__name__)
    require_live_task()
    if active():
        domains_trace: dict[str, Any] = {}
        for domain, result in (memory.raw_result.get("domains") or {}).items():
            if not isinstance(result, dict):
                domains_trace[domain] = {"result": result}
                continue
            domains_trace[domain] = {
                key: result.get(key)
                for key in (
                    "episode_ids", "retrieval_escalation", "memory_evidence_audit",
                    "evidence_slot_trace", "error", "timings", "quality",
                ) if key in result
            }
        emit(
            "retrieval", "記憶召回完成",
            status="error" if memory.error else "completed",
            data={"error": memory.error,
                  "domains": domains_trace,
                  "retrieved_domains": list(memory.domains),
                  "context": memory.context,
                  "elapsed_seconds": round(perf_counter() - retrieval_started, 6)},
        )

    memory.raw_result.setdefault("intent_planning", planned_request.trace())
    memory.raw_result["request_deadline_budget"] = None
    return RecalledTurn(
        request=request, plan=planned_request, memory=memory, messages=messages,
        delivery_id=delivery_id, recorded_at=recorded_at, clarification_of=clarification_of,
        timings={"memory_intent_seconds": round(planning_seconds, 6),
         "memory_recall_seconds": round(perf_counter() - retrieval_started, 6)},
    )
