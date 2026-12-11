"""Deliver approved replies and replay their idempotent local commits."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import hashlib
import json
import random
import re
from typing import Any
from weakref import WeakValueDictionary

from services.core.chatbot.adapter_contract import SendText
from services.core.chatbot.call_options import accepts_keyword
from services.core.chatbot.character_life import CharacterLife, private_desktop
from services.core.chatbot.delivery import DeliveryLedger, write_exchange
from services.core.chatbot.messages import split_reply_paragraphs
from services.core.chatbot.memory_receipt import PendingMemoryReceipt
from services.core.chatbot.qq_topic_review import QQ_TOPIC_POLICY_ID
from services.core.chatbot.reply_notices import is_known_failure_notice
from services.core.chatbot.sensitive_topic_filter import SENSITIVE_TOPIC_REPLY, qq_party_topic
from services.core.chatbot.trace.live import emit
from services.core.chatbot.utils.logger import setup_logger
from packages.protocol.contracts.delivery import exchange_turn_id
from packages.protocol.contracts.identity import PlatformIdentity
from packages.protocol.contracts.memory import SOURCE_LEDGER_BACKENDS, uses_source_ledger

logger = setup_logger(__name__)


def _qq_static_reply(text: str) -> bool:
    return text in {
        SENSITIVE_TOPIC_REPLY, "確認好了，這段對話的近期內容原本就是空的。長期記憶仍保留。",
    } or re.fullmatch(r"已清空這段對話的(?: [0-9]+ 則)?近期訊息。長期記憶仍保留。", text) is not None


def _qq_approval_digest(payload: dict) -> str:
    # A local outbox receipt binds approval to the immutable exchange. A policy
    # change invalidates older approvals without recovering any private history.
    fields = [QQ_TOPIC_POLICY_ID, payload["identity"], payload["conversation_key"],
              payload["user_text"], payload["reply_text"]]
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _qq_notice_payload(payload: dict) -> dict:
    return DeliveryLedger.payload(PlatformIdentity(**payload["identity"]), payload["conversation_key"],
                                  payload["user_text"], SENSITIVE_TOPIC_REPLY, commit=False)


async def send_final_reply(text: str, send_text: SendText) -> None:
    """Send the audited reply as at most three conversational paragraphs."""

    parts = split_reply_paragraphs(text)
    if not parts:
        return
    for index, part in enumerate(parts, 1):
        if index > 1:
            delay = random.uniform(0.1, 0.5)
            emit(
                "transport", "分段回覆間隔",
                data={"after": index - 1, "seconds": delay},
            )
            await asyncio.sleep(delay)
        emit(
            "transport", "傳送回答分段", status="started",
            data={"index": index, "total": len(parts), "text": part},
        )
        await send_text(part)
        emit(
            "transport", "回答分段已送出", status="completed",
            data={"index": index, "total": len(parts)},
        )


async def review_outbound(payload: dict, coordinator, reviewer) -> dict:
    platform = payload["identity"]["platform"]
    reply = payload["reply_text"]
    if platform.casefold() != "qq" or _qq_static_reply(reply):
        return payload
    if not qq_party_topic(platform, reply):
        try:
            history = [{"role": turn.role, "content": turn.content}
                       for turn in coordinator.sessions.get(payload["conversation_key"])]
            approved = await reviewer.allows(
                user_text=payload["user_text"], reply_text=reply, history=history)
            if approved is True:
                payload["qq_topic_approval"] = _qq_approval_digest(payload)
                return payload
        except Exception as exc:
            logger.warning("QQ reply review unavailable (%s)", type(exc).__name__)
    return _qq_notice_payload(payload)

@dataclass(slots=True)
class DeliveryOutbox:
    ledger: DeliveryLedger
    coordinator: Any
    journal: Any
    memory: Any
    character_life: CharacterLife | None = None
    _session_deliveries: set[str] = field(default_factory=set, init=False)

    _answer_receipts: dict[str, Callable[[PlatformIdentity, str], Awaitable[str]]] = field(
        default_factory=dict, init=False, repr=False,
    )

    _memory_receipts: dict[str, PendingMemoryReceipt] = field(default_factory=dict, init=False, repr=False)

    _commit_locks: WeakValueDictionary[str, asyncio.Lock] = field(
        default_factory=WeakValueDictionary, init=False, repr=False,
    )

    def prepare_reply(self, payload: dict, reply, claims, *, identity: PlatformIdentity,
                      source_user_text: str, remember_user_text: bool, character_exchange: bool = False):
        """Bind a pending reply to its receipt, source text and original memory store."""
        payload["source_user_text"] = source_user_text
        user_recorded_at = getattr(reply, "user_recorded_at", None)
        if isinstance(user_recorded_at, str):
            payload["user_recorded_at"] = user_recorded_at
        if (getattr(reply, "generation_metadata", None) or {}).get("explicit_end") is True:
            payload["explicit_end"] = True
        proposal = getattr(reply, "role_state_proposal", None)
        if proposal is not None:
            payload["role_state_proposal"] = proposal
            payload["role_state_user_text"] = source_user_text
        backend = getattr(self.memory, "backend_name", "sennmem")
        if uses_source_ledger(self.memory):
            payload["memory_backend"] = backend
            storage_identity = getattr(self.memory, "storage_identity", None)
            if not storage_identity:
                raise ValueError(f"{backend} backend has no initialized storage identity")
            payload["memory_store_identity"] = storage_identity
            payload["memory_user_text"] = source_user_text if remember_user_text else ""
            if (character_exchange and self.character_life and self.character_life.mode in {"active", "shadow"} and remember_user_text
                    and source_user_text and self.character_life.allows(identity, payload["conversation_key"])):
                payload["mind_handoff_mode"] = self.character_life.mode
            if not getattr(reply, "memory_recorded_at", None):
                raise ValueError("dialog delivery requires its original source time")
            payload["memory_recorded_at"] = reply.memory_recorded_at
            if getattr(reply, "dialog_clarification_of", None):
                payload["dialog_clarification_of"] = list(reply.dialog_clarification_of)
        binder = getattr(self.memory, "bind_delivered_answer", None)
        record = binder(identity, reply.memory, reply.text) if binder is not None and reply.text else None
        row = self.ledger.prepare(payload, claims, delivery_id=getattr(reply, "delivery_id", None),
                                  pending_answer=record is not None)
        if record is not None:
            self._answer_receipts[row["id"]] = record
        pending = getattr(reply, "pending_memory_receipt", None)
        if (isinstance(pending, PendingMemoryReceipt) and payload.get("commit")
                and self.character_life and self.character_life.allows(identity, payload["conversation_key"])):
            self._memory_receipts[row["id"]] = pending
        return row

    def _context_scope(self, payload):
        if not (payload.get("commit") or payload.get("working_context_only")):
            return None
        scope = getattr(getattr(self.coordinator, "sessions", None), "recovery_scope", None)
        if scope is None:
            return None
        return scope(PlatformIdentity(**payload["identity"]), payload["conversation_key"])

    def restore_recent_context(self) -> None:
        """Replay only confirmed, opted-in exchanges into the RAM-first store."""
        sessions = self.coordinator.sessions
        for row in self.ledger.recent_context_recovery(sessions.max_messages):
            payload = json.loads(row["payload"])
            if self._context_scope(payload) != row["context_scope"]:
                continue
            try:
                if payload.get("commit") and self._exchange_was_forgotten(payload, row["id"]):
                    continue
                self._restore_exchange(payload, row["id"], row["context_ack_at"])
                self._session_deliveries.add(row["id"])
            except (PermissionError, ValueError, RuntimeError, OSError) as exc:
                logger.warning("Working context recovery skipped (%s)", type(exc).__name__)

    async def commit(self, row: Any) -> None:
        # Retry scans from different conversations can find the same row.
        async with self._commit_locks.setdefault(row["id"], asyncio.Lock()):
            await self._commit_confirmed(row["id"])

    def _exchange_was_forgotten(self, payload, delivery_id) -> bool:
        identity = PlatformIdentity(**payload["identity"])
        session = payload["conversation_key"]
        erased = getattr(self.memory, "source_was_forgotten", None)
        if ((private_desktop(identity, session) or (self.character_life and self.character_life.allows(identity, session))) and erased is not None
                and payload.get("memory_backend") in SOURCE_LEDGER_BACKENDS):
            if payload.get("memory_store_identity") != getattr(self.memory, "storage_identity", None):
                raise RuntimeError("Pending desktop chat belongs to a different source store")
            return erased(identity, session, exchange_turn_id(delivery_id, "user"))
        return False

    def _restore_exchange(self, payload, delivery_id, delivered_at) -> None:
        session = payload["conversation_key"]
        source = exchange_turn_id(delivery_id, "user")
        self.coordinator.sessions.add_delivered_exchange(
            PlatformIdentity(**payload["identity"]), session, payload["user_text"], payload["reply_text"],
            user_id=source, reply_id=exchange_turn_id(delivery_id, "assistant"),
            source_user_text=payload.get("source_user_text", payload.get("memory_user_text")),
            delivered_at=delivered_at,
            user_recorded_at=payload.get("user_recorded_at") or payload.get("memory_recorded_at"))

    async def _commit_confirmed(self, delivery_id: str) -> None:
        row = self.ledger.get(delivery_id)
        if row["state"] == "committed":
            return
        if row["state"] != "delivered":
            raise ValueError("only confirmed delivery may commit conversation state")
        payload = json.loads(row["payload"])
        backend = getattr(self.memory, "backend_name", "sennmem")
        target_backend = payload.get("memory_backend", "sennmem")
        has_source = target_backend in SOURCE_LEDGER_BACKENDS
        if payload["commit"]:
            if not has_source and target_backend != "sennmem":
                raise ValueError("delivery names an unknown memory backend")
            if has_source and (not uses_source_ledger(self.memory) or not payload.get("memory_store_identity")
                               or payload["memory_store_identity"] != getattr(self.memory, "storage_identity", None)):
                raise RuntimeError(f"pending {target_backend} delivery requires its original source ledger")
        erased = payload["commit"] and self._exchange_was_forgotten(payload, delivery_id)
        if payload.get("working_context_only") and not payload["commit"]:
            if row["id"] not in self._session_deliveries:
                self._restore_exchange(payload, row["id"], row["context_ack_at"] or row["updated"])
                self._session_deliveries.add(row["id"])
        if payload["commit"] and not erased:
            # Delivery is already confirmed. Keep the actual exchange visible
            # even if a later subjective-state, journal or memory write fails.
            if row["id"] not in self._session_deliveries:
                self._restore_exchange(payload, row["id"], row["context_ack_at"] or row["updated"])
                self._session_deliveries.add(row["id"])
            proposal = payload.get("role_state_proposal")
            if (proposal is not None
                    and not (payload.get("version", 1) == 1 and is_known_failure_notice(payload["reply_text"]))):
                store = getattr(self.coordinator, "role_state_store", None)
                if store is None:
                    raise RuntimeError("pending role state requires its original state store")
                store.commit(proposal, identity=PlatformIdentity(**payload["identity"]),
                    user_text=payload["role_state_user_text"], reply_text=payload["reply_text"],
                    delivery_id=row["id"])
            if self.journal is not None:
                write_exchange(self.journal.root, row["id"], payload)
            commit_exchange = getattr(self.memory, "commit_delivered_exchange", None)
            user_text = payload.get("memory_user_text", payload["user_text"])
            if commit_exchange is not None and (has_source or target_backend == backend) and user_text:
                await commit_exchange(
                    PlatformIdentity(**payload["identity"]),
                    user_text, payload["reply_text"],
                    delivery_id=row["id"], session_id=payload["conversation_key"],
                    **({"recorded_at": payload["memory_recorded_at"]} if has_source else {}),
                    **({"clarification_of": payload["dialog_clarification_of"]}
                       if has_source and payload.get("dialog_clarification_of") else {}),
                )
        if row["answer_status"] == "pending":
            record = self._answer_receipts.get(row["id"])
            if erased:
                status = "skipped_authorization"
            elif record is None:
                status = "skipped_no_live_receipt"
            else:
                try:
                    status = await record(PlatformIdentity(**payload["identity"]), payload["reply_text"])
                except PermissionError:
                    status = "skipped_authorization"
            self.ledger.finish_answer(row["id"], status)
            self._answer_receipts.pop(row["id"], None)
        mode = payload.get("mind_handoff_mode") if payload["commit"] else None
        self.ledger.commit_with_handoff(row["id"], mode)
        if mode:
            self.retry_mind_handoffs()

    def retry_mind_handoffs(self) -> None:
        life = self.character_life
        if life is None or life.mode not in {"active", "shadow"}:
            return
        for row in self.ledger.pending_mind(life.mode):
            try:
                payload = json.loads(row["payload"])
                if (payload.get("commit") and payload.get("memory_user_text")
                        and payload.get("memory_backend") in SOURCE_LEDGER_BACKENDS
                        and payload.get("mind_handoff_mode") == life.mode):
                    identity = PlatformIdentity(**payload["identity"])
                    if not life.allows(identity, payload["conversation_key"]):
                        continue
                    project_kwargs = {"reply_text": payload.get("reply_text")} if accepts_keyword(life.project, "reply_text") else {}
                    life.project(self.memory, identity, payload["conversation_key"],
                                 row["id"], payload.get("memory_store_identity"), **project_kwargs)
                    if payload.get("explicit_end"):
                        store = getattr(getattr(life, "runtime", None), "store", None)
                        if store is not None:
                            store.pause_after_input(exchange_turn_id(row["id"], "user"))
                self.ledger.finish_handoff(row["id"])
            except Exception as exc:
                logger.warning("Character handoff remains pending (%s)", type(exc).__name__)


    async def deliver(self, row: Any, send_text: SendText) -> bool:
        ledger = self.ledger
        state = row["state"]
        if state == "committed":
            self._memory_receipts.pop(row["id"], None)
            return True
        if state in {"sending", "delivery_uncertain"}:
            self._memory_receipts.pop(row["id"], None)
            logger.error("Delivery uncertain; automatic resend blocked: %s", row["id"])
            return False
        if state == "prepared":
            payload = json.loads(row["payload"])
            # Legacy prepared QQ rows lack their original review context. Only
            # deliver a fixed notice or the exact reply approved at preparation.
            platform, reply = payload["identity"]["platform"], payload["reply_text"]
            if platform.casefold() == "qq" and not _qq_static_reply(reply):
                if qq_party_topic(platform, reply) or payload.get("qq_topic_approval") != _qq_approval_digest(payload):
                    payload = _qq_notice_payload(payload)
                    ledger.replace_prepared_payload(row["id"], payload)
                    self._answer_receipts.pop(row["id"], None)
            ledger.transition(row["id"], "prepared", "sending")
            try:
                if payload.get("single_message") is True:
                    await send_text(payload["reply_text"])
                else:
                    await send_final_reply(payload["reply_text"], send_text)
            except BaseException:
                self._answer_receipts.pop(row["id"], None)
                self._memory_receipts.pop(row["id"], None)
                ledger.transition(row["id"], "sending", "delivery_uncertain")
                raise
            try:
                scope = self._context_scope(payload)
                if scope is None:
                    ledger.transition(row["id"], "sending", "delivered")
                else:
                    ledger.transition(row["id"], "sending", "delivered", context_scope=scope)
            except Exception:
                self._answer_receipts.pop(row["id"], None)
                self._memory_receipts.pop(row["id"], None)
                # Acknowledged sends cannot be undone. Recovery treats sending as uncertain.
                logger.exception("Sends acknowledged but delivery receipt write failed: %s", row["id"])
                return True
        pending = self._memory_receipts.pop(row["id"], None)
        if pending is not None:
            try:
                payload = json.loads(ledger.get(row["id"])["payload"])
                identity = PlatformIdentity(**payload["identity"])
                if (payload.get("commit") and self.character_life
                        and self.character_life.allows(identity, payload["conversation_key"])):
                    pending.acknowledge(self.coordinator, identity, payload["conversation_key"], row["id"])
            except Exception as exc:
                # Diagnostic metadata must not change a confirmed delivery's outcome.
                logger.warning("Memory receipt unavailable (%s)", type(exc).__name__)
        try:
            await self.commit(ledger.get(row["id"]))
        except Exception:
            # Delivery succeeded. Local commit failure must never request a resend.
            logger.exception("Delivered reply commit pending: %s", row["id"])
        return True
