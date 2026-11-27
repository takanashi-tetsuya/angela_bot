"""Apply a delivered exchange to its session, journal and opted-in plugins."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any
from time import perf_counter

from services.core.chatbot.call_options import accepts_keyword
from services.core.chatbot.character_life import private_desktop
from services.core.chatbot.reply import ChatReply, require_live_task
from services.core.chatbot.turn import RecalledTurn
from services.core.chatbot.trace.live import emit
from services.core.chatbot.utils.logger import setup_logger
from packages.protocol.contracts.delivery import exchange_turn_id

if TYPE_CHECKING:
    from services.core.chatbot.chat_service import ConversationCoordinator


logger = setup_logger(__name__)


async def commit_turn(host: ConversationCoordinator, turn: RecalledTurn, chat_reply: ChatReply, started: float) -> None:
    identity, session_key = turn.request.identity, turn.request.session_key
    clean_text, memory_user_text, web_evidence = turn.request.text, turn.request.source_text, turn.request.web
    memory, reply, consolidation = turn.memory, chat_reply.text, chat_reply.memory_consolidation
    delivery_id, memory_recorded_at = chat_reply.delivery_id, chat_reply.memory_recorded_at
    clarification_of = chat_reply.dialog_clarification_of
    query, route = turn.plan.retrieval_question, turn.plan.route
    require_live_task()
    if (private_desktop(identity, session_key)
            and getattr(host.memory_system, "backend_name", None) == "sennmem-dialog"
            and host.memory_system.source_was_forgotten(identity, session_key, exchange_turn_id(delivery_id, "user"))):
        return
    postprocess_started = perf_counter()
    emit("postprocess", "記憶與日誌後處理", status="started",
         data={"growth_enabled": host.growth_worker is not None,
               "journal_enabled": host.journal is not None})
    # Delivery already succeeded: a slow/failed memory API must not
    # erase the conversation from the next turn's working context.
    host.sessions.add(session_key, "user", clean_text,
        message_id=exchange_turn_id(delivery_id, "user"), source_user_text=memory_user_text)
    host.sessions.add(session_key, "assistant", reply, message_id=exchange_turn_id(delivery_id, "assistant"),
                      reply_to=exchange_turn_id(delivery_id, "user"))
    if chat_reply.role_state_proposal is not None:
        # Independent character state: never pass it to the journal,
        # memory extractor, or ordinary generation metadata.
        host.role_state_store.commit(chat_reply.role_state_proposal,
            identity=identity, user_text=memory_user_text, reply_text=reply,
            delivery_id=delivery_id)
    commit_exchange = getattr(host.memory_system, 'commit_delivered_exchange', None)
    if commit_exchange is not None and memory_user_text and web_evidence is None:
        await commit_exchange(
            identity, memory_user_text, reply,
            delivery_id=delivery_id, session_id=session_key,
            **({"recorded_at": memory_recorded_at} if memory_recorded_at is not None else {}),
            **({"clarification_of": clarification_of} if clarification_of else {}),
        )
        life = turn.request.character_life
        if (life and life.mode in {"active", "shadow"} and not turn.request.public_group_context
                and getattr(host.memory_system, "delivered_source_text", None)):
            life.project(host.memory_system, identity, session_key, delivery_id, host.memory_system.storage_identity)
    record_answer = getattr(host.memory_system, 'record_answer', None)
    if record_answer is not None:
        try:
            # The approved text and the plugin’s capture handle belong to this delivery.
            captured = await record_answer(identity, memory, reply)
            emit('postprocess', '回答維護結果已記錄', status='completed', data=captured)
        except Exception as exc:
            # Finalization follows delivery; queue failure must never
            # cause the platform to send the same answer a second time.
            emit('postprocess', '回答維護入隊失敗', status='error',
                 data={'error': type(exc).__name__})
            logger.error('回答已完成，維護入隊失敗：%s', type(exc).__name__)
    if host.growth_worker is not None and web_evidence is None:
        enqueue = host.growth_worker.enqueue
        growth_kwargs: dict[str, Any] = {}
        if accepts_keyword(enqueue, "consolidation_decision"):
            growth_kwargs["consolidation_decision"] = consolidation
        if accepts_keyword(enqueue, "memory"):
            growth_kwargs["memory"] = memory
        await enqueue(identity, query, route, **growth_kwargs)
        emit("postprocess", "成長任務已入隊", status="completed")
    if host.journal is not None:
        ready = await host.journal.record_exchange(
            identity, clean_text, reply
        )
        emit("postprocess", "對話日誌已記錄", status="completed",
             data={"user_text": clean_text, "assistant_text": reply})
        if host.ingestion_worker is not None:
            try:
                await host.ingestion_worker.enqueue(ready)
                emit("postprocess", "匯入任務已入隊", status="completed")
            except Exception as exc:
                emit("postprocess", "匯入任務入隊失敗", status="error",
                     data={"error": type(exc).__name__})
                # A rotated .ready file is crash-recoverable and will
                # be discovered on the next worker start.
                logger.error(
                    "对话批次已落盘，但当前入队失败：%s", exc
                )
    committed_at = perf_counter()
    chat_reply.timings["postprocess_seconds"] = round(
        committed_at - postprocess_started, 6
    )
    chat_reply.timings["total_seconds"] = round(
        committed_at - started, 6
    )
    emit("postprocess", "後處理完成", status="completed",
         data={"timings": chat_reply.timings})
