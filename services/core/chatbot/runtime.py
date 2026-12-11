from __future__ import annotations

import asyncio
import base64
from collections.abc import Sequence
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass, field, replace
from hashlib import sha256
import json
import os
from pathlib import Path
from typing import Any, Awaitable, Callable

from services.core.chatbot.adapter_contract import (
    AdapterDelivery, AdapterMessage, ImageAttachment, OnPresentation, SendText, SetTyping,
)
from services.core.chatbot.character_life import CharacterLife
from services.core.personal_session_state import PersonalSessionState
from services.core.chatbot.reviewed_test import ReviewedTestFlow
from services.core.chatbot.prompts import VISION_SYSTEM, VISION_USER
from services.core.chatbot.chat_service import ConversationCoordinator
from services.core.chatbot.call_options import accepts_keyword
from services.core.chatbot.event_dedup import EventClaim, PersistentEventDeduplicator
from services.core.chatbot.delivery import DeliveryLedger
from services.core.chatbot.qq_topic_review import QQTopicReviewer
from services.core.chatbot.sensitive_topic_filter import SENSITIVE_TOPIC_REPLY, detect_sensitive_topic
from services.core.chatbot.persona import (
    apply_model_setting,
    get_persona_greeting,
    get_persona_names,
    get_reply_language,
)
from services.core.plugin_manager import forget_inactive_relationship, load_memory, load_psychology
from services.core.chatbot.startup import create_runtime
from services.core.chatbot.outbox import DeliveryOutbox, review_outbound, send_final_reply
from services.core.chatbot.memory_commands import memory_command, memory_status
from services.core.chatbot.web_answer import WebEvidence, requested_search
from services.core.chatbot.web_search import SearchResult
from services.core.chatbot.public_lookup import explicit_lookup, lookup_mentions
from services.core.chatbot.web_terms import TurnNeeds
from services.core.chatbot.llm.engine import Message
from services.core.chatbot.llm.user_settings import UserModelSettingsStore
from services.core.chatbot.messages import interim_message_key, similar_interim_messages
from services.core.personal_dialogue_turn import MAX_INTERIM_SEND_ATTEMPTS
from packages.protocol.contracts.memory import MemoryPlugin
from packages.protocol.contracts.identity import PlatformIdentity
from services.core.chatbot.conversation import ConversationJournal
from services.core.chatbot.trace.live import emit
from services.core.chatbot.utils.logger import setup_logger

logger = setup_logger(__name__)


async def _send_domestic_topic_notice(
    identity: PlatformIdentity, text: str, send_text: SendText
) -> bool | None:
    category = detect_sensitive_topic(identity.platform, text)
    if category is None:
        return None
    # This gate records only the category and never writes a memory journal entry.
    emit(
        "route", "國內平台敏感話題攔截", status="completed",
        data={"platform": identity.platform, "category": category},
    )
    try:
        await send_text(SENSITIVE_TOPIC_REPLY)
    except Exception:
        emit("transport", "敏感話題提示發送失敗", status="error")
        logger.exception("发送 %s 敏感话题提示失败", identity.platform)
        return False
    emit("transport", "敏感話題提示已送出", status="completed")
    return True


@dataclass(slots=True)
class AdapterRuntime:
    """Process-wide services injected into every enabled transport adapter."""

    memory: MemoryPlugin
    journal: ConversationJournal
    model_settings_store: UserModelSettingsStore
    coordinator: ConversationCoordinator
    vision_engine: Any
    semaphore: asyncio.Semaphore
    event_deduplicator: PersistentEventDeduplicator
    delivery_ledger: DeliveryLedger | None = None
    qq_topic_reviewer: QQTopicReviewer | None = field(default_factory=QQTopicReviewer)
    _outbox: DeliveryOutbox | None = field(default=None, init=False, repr=False)
    _delivery_locks: dict[str, asyncio.Lock] = field(default_factory=dict)
    _role_state_locks: dict[str, asyncio.Lock] = field(default_factory=dict)
    _closed: bool = False
    session_state: PersonalSessionState = field(default_factory=PersonalSessionState, init=False, repr=False)
    _reviewed_tests: ReviewedTestFlow = field(default_factory=ReviewedTestFlow, init=False, repr=False)
    web_term_engine: Any | None = None
    # Short-lived public excerpts are scoped to the participant and conversation.
    _mention_cache: dict[tuple[str, str], dict[str, tuple[float, tuple[SearchResult, ...]]]] = field(
        default_factory=dict, init=False, repr=False,
    )
    turn_classifier: Callable[..., Awaitable[TurnNeeds]] | None = None

    psychology_plugin: Any | None = None
    character_life: CharacterLife | None = None
    role_state_path: Path | None = None
    sandbox_flow: Any | None = None

    @property
    def outbox(self) -> DeliveryOutbox:
        """Bind the process ledger once; recovery shares its delivered-session state."""
        ledger = self.delivery_ledger
        if ledger is None:
            raise RuntimeError("durable delivery requires a delivery ledger")
        existing = getattr(self, "_outbox", None)
        if existing is None or existing.ledger is not ledger:
            self._outbox = DeliveryOutbox(
                ledger, self.coordinator, getattr(self, "journal", None), getattr(self, "memory", None),
                character_life=getattr(self, "character_life", None),
            )
        return self._outbox

    @classmethod
    async def create(
        cls, *, memory_factory: Callable[[Path], MemoryPlugin] = load_memory,
        psychology_factory=load_psychology, character_life=None, engine_factory=None,
    ) -> "AdapterRuntime":
        return await create_runtime(cls, memory_factory=memory_factory, psychology_factory=psychology_factory,
                                    character_life=character_life, engine_factory=engine_factory)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        results: list[Exception] = []
        try:
            reviewed = getattr(self, "_reviewed_tests", None)
            if reviewed is not None:
                await reviewed.close()
        except Exception as exc:
            results.append(exc)
        try:
            close_sandbox = getattr(self.sandbox_flow, "close", None)
            if close_sandbox is not None:
                close_sandbox()
        except Exception as exc:
            results.append(exc)
        try:
            sessions = getattr(self.coordinator, "sessions", None)
            close_sessions = getattr(sessions, "close", None)
            if close_sessions is not None:
                close_sessions()
        except Exception as exc:
            results.append(exc)
        try:
            notes = getattr(self.coordinator, "memory_notes", None)
            if notes is not None:
                notes.close()
        except Exception as exc:
            results.append(exc)
        psychology = self.psychology_plugin or getattr(self.coordinator, "role_state_store", None)
        if psychology is not None:
            try:
                psychology.close()
            except Exception as exc:
                results.append(exc)
        if self.delivery_ledger is not None:
            try:
                self.delivery_ledger.close()
            except Exception as exc:
                results.append(exc)
        try:
            self.event_deduplicator.close()
        except Exception as exc:
            results.append(exc)
        try:
            await self.memory.close()
        except Exception as exc:
            results.append(exc)
        if results:
            raise ExceptionGroup("failed to close adapter runtime", results)

    async def memory_status(self, identity: PlatformIdentity, *, conversation_key: str | None = None) -> str:
        return await memory_status(self.memory, identity, conversation_key=conversation_key)

    async def command_reply(
        self,
        identity: PlatformIdentity,
        command_line: str,
        *,
        conversation_key: str | None = None,
    ) -> str | None:
        from services.core.chatbot.environment_status import environment_reply

        from services.mind.task_facade import authorized_dispatch
        goal_reply = await authorized_dispatch(getattr(self, "character_life", None),
                                               identity, conversation_key, command_line)
        if goal_reply is not None:
            return goal_reply

        sandbox = getattr(self, "sandbox_flow", None)
        if sandbox is not None:
            sandbox_reply = await sandbox.reply(identity, command_line, conversation_key)
            if sandbox_reply is not None:
                return sandbox_reply

        reviewed = getattr(self, "_reviewed_tests", None)
        if reviewed is not None:
            proposal = await reviewed.reply(identity, command_line, conversation_key)
            if proposal is not None:
                return proposal
        environment = await environment_reply(identity, command_line, conversation_key)
        if environment is not None:
            return environment
        parts = command_line.strip().split()
        if not parts or not parts[0].startswith("/"):
            return None
        command = parts[0][1:].split("@", 1)[0].casefold()
        args = parts[1:]
        if command == "work":
            from services.mind.scheduled_work import authorized_command
            command_args = command_line.strip().split(maxsplit=1)
            return authorized_command(getattr(self, "character_life", None), identity,
                                      conversation_key, command_args[1] if len(command_args) > 1 else "")
        if command == "search":
            # The conversation path performs the lookup inside its concurrency and delivery boundaries.
            return None
        if command == "start":
            greeting = get_persona_greeting()
            if os.getenv("ANGELA_SOURCE_URL", "").strip():
                greeting += "\n\n輸入 /source 查看此版本的原始碼。"
            return greeting
        if command == "source":
            source_url = os.getenv("ANGELA_SOURCE_URL", "").strip()
            return f"此版本的對應原始碼：{source_url}" if source_url else "可向本服務的管理者索取此版本的對應原始碼。"
        if command == "identity":
            return (
                f"平台：{identity.platform}\n"
                f"平台用户 ID：{identity.platform_user_id}\n"
                f"显示名：{identity.display_name}"
            )
        if command == "checkin":
            return "主動問候目前支援 Telegram 私聊。可以在與我的 Telegram 私聊中輸入 /checkin 查看用法。"
        if command == "clear":
            cache = getattr(self, "_mention_cache", None)
            if cache is not None:
                cache.pop((identity.key, conversation_key or identity.key), None)
            if conversation_key is None:
                removed = self.coordinator.clear_recent_context(identity)
            else:
                removed = self.coordinator.clear_recent_context(
                    identity, conversation_key=conversation_key
                )
            if removed == 0:
                return "確認好了，這段對話的近期內容原本就是空的。長期記憶仍保留。"
            count = f" {removed} 則" if removed is not None else ""
            return f"已清空這段對話的{count}近期訊息。長期記憶仍保留。"
        if command == "memory_evidence":
            from services.core.chatbot.memory_receipt import previous_receipt, render_receipt
            life = getattr(self, "character_life", None)
            if not life or not life.allows(identity, conversation_key):
                return "この会話では記憶参照記録を確認できないわ。"
            return render_receipt(previous_receipt(self.coordinator, identity, conversation_key, life))
        if command == "memory_status":
            return await self.memory_status(identity, conversation_key=conversation_key)
        if command in {"tei", "episodes", "forget_episode"}:
            life = getattr(self, "character_life", None)
            forget = self._forget_character_source if life and life.allows(identity, conversation_key) else None
            result = await memory_command(self.memory, identity, command, args, conversation_key, on_forget=forget)
            if result is not None:
                return result
        if command == "model":
            return apply_model_setting(self.model_settings_store, identity, args)
        return (
            "未知命令。可用命令：/start、/source、/identity、/clear、"
            "/memory_status、/memory_evidence、/episodes、/forget_episode、/tei、/search、/model。"
        )

    def _forget_character_source(self, identity, session, source_id) -> None:
        notes = getattr(self.coordinator, "memory_notes", None)
        if notes is not None:
            notes.forget_source(source_id)
        self.character_life.forget(identity, session, source_id)
        roles = getattr(self.coordinator, "role_state_store", None)
        if roles is not None or self.role_state_path is not None:
            known = self.memory.delivered_source_text(identity, session, source_id) is not None
            if roles is not None:
                roles.forget_source(identity, source_id, known_source=known)
            else:
                forget_inactive_relationship(self.role_state_path, identity, source_id, known_source=known)
        self.coordinator.sessions.forget_exchange(session, source_id, identity=identity)
        self._mention_cache.pop((identity.key, session), None)

    async def describe_images(self, images: Sequence[ImageAttachment]) -> str:
        if not images:
            return ""
        content: list[dict[str, Any]] = [
            {
                "type": "text",
                "text": VISION_USER,
            }
        ]
        for payload, mime_type in images:
            encoded = base64.b64encode(payload).decode("ascii")
            content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime_type};base64,{encoded}"},
                }
            )
        return await self.vision_engine.generate_response(
            [Message(role="user", content=content)],
            system_prompt=VISION_SYSTEM,
            task_context="adapter:vision",
        )

    async def retry_delivery_commits(self) -> None:
        await self._retry_delivery_commits()

    async def _deliver_tool_followup(
        self,
        *,
        identity: PlatformIdentity,
        conversation_key: str | None,
        prompt_text: str,
        send_text: SendText,
        set_typing: SetTyping | None = None,
    ) -> None:
        """Let Angela read a completed /sandbox_approve receipt and reply immediately."""
        if set_typing is not None:
            with suppress(Exception):
                await set_typing(True)
        try:
            async with self.semaphore:
                handle_options: dict[str, Any] = {}
                life = getattr(self, "character_life", None)
                if (
                    life
                    and life.allows(identity, conversation_key)
                    and accepts_keyword(self.coordinator.handle, "character_life")
                ):
                    handle_options["character_life"] = life
                reply = await self.coordinator.handle(
                    identity=identity,
                    text=prompt_text,
                    conversation_key=conversation_key,
                    defer_commit=True,
                    **handle_options,
                )
            text = str(getattr(reply, "text", "") or "").strip()
            if not text:
                return
            await send_text(text)
            from uuid import uuid4
            from packages.protocol.contracts.delivery import exchange_turn_id
            delivery_id = uuid4().hex
            reply_id = exchange_turn_id(delivery_id, "assistant")
            target_session = conversation_key or identity.key
            if hasattr(self.coordinator.sessions, "add_delivered_assistant_turn"):
                try:
                    self.coordinator.sessions.add_delivered_assistant_turn(
                        identity, target_session, text, reply_id=reply_id,
                    )
                except PermissionError:
                    self.coordinator.sessions.add(target_session, "assistant", text, message_id=reply_id)
            else:
                self.coordinator.sessions.add(target_session, "assistant", text, message_id=reply_id)
            life = getattr(self, "character_life", None)
            record_reply = getattr(life, "record_assistant_reply", None) if life is not None else None
            if callable(record_reply):
                with suppress(Exception):
                    record_reply(identity, target_session, reply_id=reply_id, text=text)
            if self.journal is not None:
                with suppress(Exception):
                    await self.journal.record_exchange(identity, "[sandbox execution completed]", text)
        except Exception:
            logger.exception("发送 %s 沙盒执行后续回复失败", identity.platform)
        finally:
            if set_typing is not None:
                with suppress(Exception):
                    await set_typing(False)

    def _turn_owner_key(self, identity: PlatformIdentity, session: str) -> str:
        # The canonical personal owner may have two transport identities.
        # Only the authenticated private surfaces share ordering.
        owner = getattr(getattr(self.coordinator, "sessions", None), "personal_owner", None)
        return owner.memory_scope(identity, session)[0].key if owner and owner.allows(identity, session) else identity.key

    def _role_state_lock(self, identity_key: str) -> asyncio.Lock | None:
        if getattr(self.coordinator, "role_state_store", None) is None:
            return None
        if not hasattr(self, "_role_state_locks"):
            self._role_state_locks = {}
        # Scope by stable user rather than room or dynamic persona: every
        # persona state for this user sees delivered predecessors in order.
        return self._role_state_locks.setdefault(identity_key, asyncio.Lock())

    async def _retry_delivery_commits(self, *, identity_key: str | None = None,
                                      role_lock_held: bool = False) -> None:
        if getattr(self, "delivery_ledger", None) is None:
            return
        self.outbox.retry_mind_handoffs()
        for row in self.delivery_ledger.pending_commits():
            try:
                if getattr(self.coordinator, "role_state_store", None) is None:
                    await self.outbox.commit(row)
                    continue
                payload = json.loads(row["payload"])
                owner = self._turn_owner_key(PlatformIdentity(**payload["identity"]), payload["conversation_key"])
                if identity_key is not None and owner != identity_key:
                    continue
                if role_lock_held:
                    if owner != identity_key:
                        raise ValueError("role-state retry requires the matching user lock")
                    await self.outbox.commit(row)
                else:
                    async with self._role_state_lock(owner):
                        await self.outbox.commit(row)
            except Exception:
                logger.exception("Delivered reply commit pending: %s", row["id"])

    async def _review_outbound(self, payload: dict) -> dict:
        return await review_outbound(payload, self.coordinator, getattr(self, "qq_topic_reviewer", None))

    async def process_message(
        self, *, identity: PlatformIdentity, text: str, send_text: SendText,
        conversation_key: str | None = None, set_typing: SetTyping | None = None,
        images: list[tuple[bytes, str]] | None = None,
        event_claims: list[EventClaim] | None = None,
        public_group_context: str = "",
        on_presentation: OnPresentation | None = None,
        voice_turn: bool = False,
    ) -> bool:
        """Compatibility entry point for existing keyword-based callers."""
        return await self.handle_message(
            AdapterMessage(
                identity=identity, text=text, conversation_key=conversation_key,
                images=tuple(images or ()), event_claims=tuple(event_claims or ()),
                public_group_context=public_group_context, voice_turn=voice_turn,
            ),
            AdapterDelivery(send_text=send_text, set_typing=set_typing, on_presentation=on_presentation),
        )

    async def handle_message(self, message: AdapterMessage, delivery: AdapterDelivery) -> bool:
        """Admit, serialize, recover or process a turn on behalf of any transport."""
        if not hasattr(self, "_delivery_locks"):
            self._delivery_locks = {}
        if not hasattr(self, "delivery_ledger"):
            self.delivery_ledger = None
        identity = message.identity
        key = message.session_key
        from services.core.foreground_admission import foreground_admission
        async with AsyncExitStack() as locks:
            life = getattr(self, "character_life", None)
            locks.enter_context(foreground_admission(life, identity, key))
            if not hasattr(self, "session_state"):
                self.session_state = PersonalSessionState()
            send_text, settle = locks.enter_context(self.session_state.admission(
                allowed=bool(life and life.allows(identity, key)), send=delivery.send_text))
            owner_key = self._turn_owner_key(identity, key)
            role_lock = self._role_state_lock(owner_key)
            if role_lock is not None:
                await locks.enter_async_context(role_lock)
            scope = getattr(getattr(self.coordinator, "sessions", None), "scope_key", lambda value: value)(key)
            await locks.enter_async_context(self._delivery_locks.setdefault(scope, asyncio.Lock()))
            if role_lock is None:
                await self.retry_delivery_commits()
            else:
                # This lock spans planning, generation, sending and commit.
                # Other users' pending writes must acquire their own locks.
                await self._retry_delivery_commits(identity_key=owner_key, role_lock_held=True)
            if message.event_claims and self.delivery_ledger is not None:
                row = self.delivery_ledger.find(message.event_claims)
                if row is not None:
                    payload = json.loads(row["payload"])
                    if payload["identity"]["platform"] != identity.platform or payload["identity"]["platform_user_id"] != identity.platform_user_id or payload["conversation_key"] != key:
                        raise ValueError("delivery event identity mismatch")
                    try:
                        handled = await self.outbox.deliver(row, send_text)
                        settle(handled)
                        return handled
                    except Exception:
                        logger.exception("Persisted delivery failed")
                        settle(False)
                        return False
            handled = await self._process_message(message, replace(delivery, send_text=send_text))
            settle(handled)
            return handled

    async def _look_up_mentions(
        self, identity: PlatformIdentity, original_text: str, *, terms: tuple[str, ...] | None = None,
        conversation_key: str | None = None,
    ) -> WebEvidence | None:
        return await lookup_mentions(
            identity, original_text, terms=terms, conversation_key=conversation_key,
            engine=self.web_term_engine, cache_by_scope=self._mention_cache,
        )

    async def _process_message(self, message: AdapterMessage, delivery: AdapterDelivery) -> bool:
        identity = message.identity
        conversation_key = message.conversation_key
        send_text, set_typing = delivery.send_text, delivery.set_typing
        clean_text = message.text.strip()
        source_user_text = clean_text
        interim_outcomes: dict[str, str] | None = None
        claims = sorted((claim.platform, claim.account_scope, claim.event_id) for claim in message.event_claims)

        def interim_id(sequence: int) -> str:
            key = json.dumps(["interim", identity.key, message.session_key, claims, sequence])
            return sha256(key.encode()).hexdigest()[:32]

        async def send_interim(text: str, sequence: int) -> str:
            nonlocal interim_outcomes
            ledger = self.delivery_ledger
            if interim_outcomes is None:
                interim_outcomes = {}
                if ledger is not None and claims:
                    # Recover just this inbound workflow's delivery slots. A retry can
                    # propose the same message at a different sequence number.
                    for slot in range(1, MAX_INTERIM_SEND_ATTEMPTS + 1):
                        try:
                            previous = ledger.get(interim_id(slot))
                        except KeyError:
                            continue
                        state = previous["state"]
                        key = interim_message_key(json.loads(previous["payload"])["reply_text"])
                        if state in {"delivered", "committed"}:
                            interim_outcomes[key] = "already_delivered"
                        elif state in {"sending", "delivery_uncertain"}:
                            interim_outcomes.setdefault(key, "unavailable")
            key = interim_message_key(text)
            if key in interim_outcomes:
                return interim_outcomes[key]
            if any(status == "already_delivered" and similar_interim_messages(key, sent)
                   for sent, status in interim_outcomes.items()):
                return "possible_duplicate"

            known_slot = False
            try:
                if ledger is None:
                    await send_text(text)
                    delivered = True
                else:
                    payload = DeliveryLedger.payload(identity, conversation_key, "", text, commit=False)
                    payload["single_message"] = True
                    delivery_id = interim_id(sequence) if claims else None
                    row = None
                    if delivery_id is not None:
                        with suppress(KeyError):
                            row = ledger.get(delivery_id)
                    if row is None:
                        row = ledger.prepare(payload, (), delivery_id=delivery_id)
                    else:
                        known_slot = row["state"] != "prepared"
                        previous_payload = json.loads(row["payload"])
                        if previous_payload != payload:
                            if "single_message" in previous_payload or {**previous_payload, "single_message": True} != payload:
                                return "unavailable"
                            if not known_slot:
                                ledger.replace_prepared_payload(row["id"], payload)
                                row = ledger.get(row["id"])
                    delivered = await self.outbox.deliver(row, send_text)
            except Exception:
                logger.warning("Could not confirm intermediate message delivery", exc_info=True)
                delivered = False
            interim_outcomes[key] = "already_delivered" if delivered else "unavailable"
            return "delivered" if delivered and not known_slot else interim_outcomes[key]

        async def local_send(reply_text: str, *, working_context_only=False) -> None:
            payload = await self._review_outbound(DeliveryLedger.payload(
                identity, conversation_key, clean_text, reply_text, commit=False))
            if working_context_only and payload["reply_text"] == reply_text:
                payload["working_context_only"] = True
            if self.delivery_ledger is not None:
                row = self.delivery_ledger.prepare(payload, message.event_claims)
                if not await self.outbox.deliver(row, send_text):
                    raise RuntimeError("local reply delivery uncertain")
            else:
                await send_text(payload["reply_text"])
                if payload.get("working_context_only"):
                    from uuid import uuid4
                    from packages.protocol.contracts.delivery import exchange_turn_id
                    delivery_id = uuid4().hex
                    self.coordinator.sessions.add_delivered_exchange(
                        identity, message.session_key, clean_text, payload["reply_text"],
                        user_id=exchange_turn_id(delivery_id, "user"),
                        reply_id=exchange_turn_id(delivery_id, "assistant"), source_user_text=clean_text)

        filtered = await _send_domestic_topic_notice(identity, clean_text, local_send)
        if filtered is not None:
            return filtered
        emit(
            "route", "平台輸入", status="started",
            data={"platform": identity.platform, "text": clean_text,
                  "image_count": len(message.images)},
        )
        command = await self.command_reply(
            identity, clean_text, conversation_key=conversation_key
        )
        if command is not None:
            try:
                emit("route", "本地指令", data={"reply": command})
                emit("transport", "傳送指令回覆", status="started", data={"text": command})
                await local_send(command, working_context_only=bool(getattr(command, "narrated", False)))
                emit("transport", "指令回覆已送出", status="completed")
                follow_up = getattr(command, "follow_up_prompt", None)
                if follow_up:
                    await self._deliver_tool_followup(
                        identity=identity,
                        conversation_key=conversation_key,
                        prompt_text=follow_up,
                        send_text=send_text,
                        set_typing=set_typing,
                    )
                return True
            except Exception:
                emit("transport", "指令回覆傳送失敗", status="error")
                logger.exception("发送 %s 命令回复失败", identity.platform)
                return False

        search_request = requested_search(source_user_text)
        image_rows = message.images if search_request is None else ()
        if image_rows and getattr(self.vision_engine, "accepts_images", True) is False:
            emit("route", "目前模型僅支援文字", status="skipped")
            if not clean_text:
                await local_send("我目前只能讀文字。可以描述一下圖片，或把裡面想問的文字貼給我嗎？")
                return True
            clean_text += "\n\n[目前的模型只能讀取上面的文字，無法查看附圖。]"
            image_rows = ()
        if image_rows:
            try:
                emit(
                    "route", "圖片理解", status="started",
                    data={"image_count": len(image_rows),
                          "mime_types": [mime for _body, mime in image_rows]},
                )
                description = await self.describe_images(image_rows)
                filtered = await _send_domestic_topic_notice(identity, description, local_send)
                if filtered is not None:
                    return filtered
                emit("route", "圖片理解完成", status="completed", data={"description": description})
                clean_text = (
                    f"{clean_text}\n\n[用户发送的图片内容：{description}]"
                    if clean_text
                    else f"[用户发送的图片内容：{description}]"
                )
            except Exception as exc:
                emit("route", "圖片理解失敗", status="error", data={"error": type(exc).__name__})
                logger.exception("平台图片理解失败")
                clean_text = (
                    f"{clean_text}\n\n[用户发送了图片，但视觉解析失败]"
                    if clean_text
                    else "[用户发送了图片，但视觉解析失败]"
                )
        if not clean_text:
            emit("route", "空白訊息略過", status="skipped")
            return True

        if set_typing is not None:
            with suppress(Exception):
                await set_typing(True)
        answer_send_started = False
        answer_sent = False
        mentioned_web_lookup = None
        try:
            async with self.semaphore:
                emit("route", "進入對話協調器", status="started", data={"text": clean_text})
                handle_options = {}
                if message.voice_turn:
                    handle_options["voice_turn"] = True
                if search_request is not None:
                    lookup = await explicit_lookup(search_request)
                    if isinstance(lookup, str):
                        answer_send_started = True
                        await local_send(lookup)
                        return True
                    handle_options["web_evidence"] = lookup
                elif source_user_text and getattr(self, "web_term_engine", None) is not None:
                    from services.core.chatbot.public_search_agent import native_supported
                    auto_lookup = os.getenv("ANGELA_AUTO_PUBLIC_LOOKUP", "1").strip().casefold() not in {"0", "false", "no", "off"}
                    life = getattr(self, "character_life", None)
                    personal = bool(life and life.allows(identity, conversation_key))
                    engines = [getattr(self.coordinator, "chat_engine", None),
                               getattr(self.coordinator, "fast_chat_engine", None)]
                    native_available = (personal and not image_rows and not message.public_group_context and not message.voice_turn
                                        and native_supported(engines[0])
                                        and (engines[1] is None or native_supported(engines[1])))
                    native = native_available and auto_lookup
                    if native and accepts_keyword(self.coordinator.handle, "native_public_tool"):
                        handle_options["native_public_tool"] = True
                    # Route on the original human message only. When an image is
                    # present, keep recall and appraisal for the full multimodal turn.
                    terms = None
                    classifier = getattr(self, "turn_classifier", None)
                    if classifier is not None and not image_rows:
                        classifier_options = {"persona_names": get_persona_names()}
                        if native_available and accepts_keyword(classifier, "allow_public_retry"):
                            classifier_options["allow_public_retry"] = False
                        needs = await classifier(source_user_text, self.web_term_engine, **classifier_options)
                        handle_options["turn_needs"] = needs
                        terms = needs.terms
                        logger.info("Public entity routing: terms=%d, routing_failed=%s",
                                    len(terms), getattr(needs, "routing_failed", False))
                        emit("route", "判斷本輪需要的資料", data={"memory_scope": needs.memory_scope,
                             "social_plan": needs.social_plan, "public_term_count": len(terms)})
                    if auto_lookup and not native_available and (terms is None or terms):
                        # Public lookup overlaps recall and appraisal. Never send
                        # surrounding dialogue to a search provider.
                        mentioned_web_lookup = asyncio.create_task(
                            self._look_up_mentions(identity, source_user_text, terms=terms,
                                                   conversation_key=conversation_key))
                        handle_options["mentioned_web_lookup"] = mentioned_web_lookup
                life = getattr(self, "character_life", None)
                if (life and not message.public_group_context and search_request is None
                        and life.allows(identity, conversation_key) and not image_rows
                        and accepts_keyword(self.coordinator.handle, "character_life")):
                    handle_options["character_life"] = life
                    if (identity.platform in {"desktop", "telegram"} and not message.voice_turn
                            and accepts_keyword(self.coordinator.handle, "send_interim")):
                        handle_options["send_interim"] = send_interim
                if message.public_group_context:
                    handle_options["public_group_context"] = message.public_group_context
                if accepts_keyword(self.coordinator.handle, "source_user_text"):
                    handle_options["source_user_text"] = source_user_text
                reply = await self.coordinator.handle(
                    identity=identity,
                    text=clean_text,
                    conversation_key=conversation_key,
                    defer_commit=True,
                    **handle_options,
                )
                if reply.memory.error:
                    emit(
                        "retrieval", "記憶檢索降級", status="error",
                        data={"error": reply.memory.error},
                    )
                    logger.warning(
                        "memory retrieval degraded for %s: %s",
                        identity.key,
                        reply.memory.error,
                    )
                verify_text = getattr(reply, "assert_text_identity", None)
                if verify_text is not None:
                    verify_text()
                payload = await self._review_outbound(DeliveryLedger.payload(
                    identity, conversation_key, clean_text, reply.text, commit=True))
                if not payload["commit"]:
                    answer_send_started = True
                    await local_send(SENSITIVE_TOPIC_REPLY)
                    return True
                if delivery.on_presentation is not None:
                    metadata = getattr(reply, "generation_metadata", None) or {}
                    appraisal = metadata.get("social_reasoning", {})
                    cue = appraisal.get("presentation")
                    if (cue and appraisal.get("status") == "ready"
                            and metadata.get("producer_stage", "").startswith("writer_")
                            and metadata.get("final_gate_state", "approved") == "approved"):
                        await delivery.on_presentation(emotion=cue.get("emotion"), action=cue.get("action"))
                emit(
                    "transport", "傳送最終回答", status="started",
                    data={"text": reply.text,
                          "route": getattr(getattr(reply, "route", None), "intensity", ""),
                          "generation_metadata": getattr(reply, "generation_metadata", None)},
                )
                if self.delivery_ledger is not None:
                    row = self.outbox.prepare_reply(
                        payload, reply, message.event_claims, identity=identity, source_user_text=source_user_text,
                        remember_user_text=search_request is None, character_exchange="character_life" in handle_options,
                    )
                    answer_send_started = True
                    return await self.outbox.deliver(row, send_text)
                answer_send_started = True
                await send_final_reply(payload["reply_text"], send_text)
                answer_sent = True
                emit("transport", "最終回答已送出", status="completed",
                     data={"characters": len(reply.text)})
                finalize = getattr(reply, "finalize", None)
                if finalize is not None:
                    await finalize()
                emit("postprocess", "本輪持久化完成", status="completed",
                     data={"timings": getattr(reply, "timings", None)})
                return True
        except Exception as exc:
            emit("route", "本輪處理失敗", status="error",
                 data={"error": type(exc).__name__,
                       "answer_send_started": answer_send_started})
            logger.exception("处理 %s 消息失败", identity.platform)
            if not answer_send_started:
                with suppress(Exception):
                    failure_reply = ("今回は返事をまとめられなかったわ。もう一度聞いてくれる？"
                                     if get_reply_language() == "ja" else f"这次处理失败了：{type(exc).__name__}")
                    emit("transport", "傳送錯誤回覆", status="started",
                         data={"text": failure_reply})
                    await local_send(failure_reply)
                    emit("transport", "錯誤回覆已送出", status="completed")
            return answer_sent
        finally:
            if mentioned_web_lookup is not None:
                if not mentioned_web_lookup.done() and not mentioned_web_lookup.cancelling():
                    mentioned_web_lookup.cancel()
                with suppress(asyncio.CancelledError):
                    await mentioned_web_lookup
            if set_typing is not None:
                with suppress(Exception):
                    await set_typing(False)
