"""Apply a delivered exchange to its session, journal and opted-in plugins."""
from __future__ import annotations

from typing import TYPE_CHECKING
from time import perf_counter

from services.core.chatbot.character_life import private_desktop
from services.core.chatbot.reply import ChatReply, require_live_task
from services.core.chatbot.turn import RecalledTurn
from services.core.chatbot.trace.live import emit
from services.core.chatbot.utils.logger import setup_logger
from packages.protocol.contracts.delivery import exchange_turn_id
from packages.protocol.contracts.memory import uses_source_ledger

if TYPE_CHECKING:
    from services.core.chatbot.chat_service import ConversationCoordinator


logger = setup_logger(__name__)


async def commit_turn(host: ConversationCoordinator, turn: RecalledTurn, chat_reply: ChatReply, started: float, *, delivered=True) -> None:
    identity, session_key = turn.request.identity, turn.request.session_key
    clean_text, memory_user_text, web_evidence = turn.request.text, turn.request.source_text, turn.request.web
    memory, reply = turn.memory, chat_reply.text
    delivery_id, memory_recorded_at = chat_reply.delivery_id, chat_reply.memory_recorded_at
    clarification_of = chat_reply.dialog_clarification_of
    require_live_task()
    if (private_desktop(identity, session_key)
            and uses_source_ledger(host.memory_system)
            and host.memory_system.source_was_forgotten(identity, session_key, exchange_turn_id(delivery_id, "user"))):
        return
    postprocess_started = perf_counter()
    emit("postprocess", "記憶與日誌後處理", status="started",
         data={"journal_enabled": host.journal is not None})
    # Delivery already succeeded: a slow/failed memory API must not
    # erase the conversation from the next turn's working context.
    source_id = exchange_turn_id(delivery_id, "user")
    reply_id = exchange_turn_id(delivery_id, "assistant")
    if delivered:
        pending = chat_reply.pending_memory_receipt
        if pending is not None:
            pending.acknowledge(host, identity, session_key, delivery_id)
        host.sessions.add_delivered_exchange(
            identity, session_key, clean_text, reply, user_id=source_id,
            reply_id=reply_id, source_user_text=memory_user_text,
            user_recorded_at=chat_reply.user_recorded_at or memory_recorded_at)
    else:
        # Calling the coordinator directly (without defer_commit) has no
        # transport acknowledgement. Preserve legacy ephemeral behavior only.
        source = turn.messages[-1]
        host.sessions.add(session_key, "user", clean_text, message_id=source_id,
                          source_user_text=memory_user_text, added_at=source.added_at,
                          recorded_at=source.recorded_at)
        host.sessions.add(session_key, "assistant", reply, message_id=reply_id, reply_to=source_id)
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
            life.project(host.memory_system, identity, session_key, delivery_id, host.memory_system.storage_identity,
                         reply_text=reply)
            if chat_reply.generation_metadata.get("explicit_end"):
                store = getattr(getattr(life, "runtime", None), "store", None)
                if store is not None:
                    store.pause_after_input(source_id)
    record_answer = getattr(host.memory_system, 'record_answer', None)
    if record_answer is not None and reply:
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
    if host.journal is not None:
        await host.journal.record_exchange(identity, clean_text, reply)
        emit("postprocess", "對話日誌已記錄", status="completed",
             data={"user_text": clean_text, "assistant_text": reply})
    committed_at = perf_counter()
    chat_reply.timings["postprocess_seconds"] = round(
        committed_at - postprocess_started, 6
    )
    chat_reply.timings["total_seconds"] = round(
        committed_at - started, 6
    )
    emit("postprocess", "後處理完成", status="completed",
         data={"timings": chat_reply.timings})
