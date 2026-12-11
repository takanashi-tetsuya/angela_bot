from __future__ import annotations

import asyncio
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Protocol

from packages.protocol.contracts.identity import PlatformIdentity
from services.core.chatbot.adapter_contract import (
    AdapterDelivery, AdapterMessage, ImageAttachment, MessageHandler, SendText, SetTyping,
)
from services.core.chatbot.delivery import DeliveryLedger
from services.core.chatbot.event_dedup import EventClaim, PersistentEventDeduplicator
from services.core.chatbot.trace.live import emit, turn
from services.core.chatbot.utils.logger import setup_logger

logger = setup_logger(__name__)


class DispatchRuntime(MessageHandler, Protocol):
    delivery_ledger: DeliveryLedger | None
    event_deduplicator: PersistentEventDeduplicator


@dataclass(slots=True)
class _PendingBatch:
    identity: PlatformIdentity
    delivery: AdapterDelivery
    on_delivered: Callable[[], None] | None
    texts: list[str] = field(default_factory=list)
    images: list[ImageAttachment] = field(default_factory=list)
    claims: list[EventClaim] = field(default_factory=list)
    revision: int = 0


class DebouncedDispatcher:
    """Merge rapid messages per conversation while serializing each identity."""

    def __init__(self, runtime: DispatchRuntime, wait_seconds: float | None = None):
        self.runtime = runtime
        self.wait_seconds = (
            float(os.getenv("BOT_DEBOUNCE_WAIT", "2.0"))
            if wait_seconds is None
            else wait_seconds
        )
        self._pending: dict[tuple[str, str], _PendingBatch] = {}
        self._tasks: dict[tuple[str, str], asyncio.Task[None]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._recoveries: set[asyncio.Task] = set()

    def submit(
        self,
        *,
        conversation_key: str,
        identity: PlatformIdentity,
        text: str,
        send_text: SendText,
        set_typing: SetTyping | None = None,
        images: Sequence[ImageAttachment] | None = None,
        event_id: str | None = None,
        event_scope: str | None = None,
        on_delivered: Callable[[], None] | None = None,
    ) -> bool:
        clean_text = text.strip()
        options = AdapterDelivery(send_text=send_text, set_typing=set_typing)
        scope = event_scope or conversation_key
        ledger = getattr(self.runtime, "delivery_ledger", None)
        if event_id and ledger is not None:
            existing_claim = EventClaim(identity.platform, scope, event_id)
            previous = ledger.find((existing_claim,))
            if previous is not None:
                async def recover() -> None:
                    lock = self._locks.setdefault(conversation_key, asyncio.Lock())
                    async with lock:
                        await self.runtime.handle_message(
                            AdapterMessage(identity=identity, conversation_key=conversation_key,
                                           text=text, event_claims=(existing_claim,)),
                            options,
                        )
                task = asyncio.create_task(recover())
                self._recoveries.add(task)
                def recovered(task: asyncio.Task) -> None:
                    self._recoveries.discard(task)
                    if not task.cancelled() and task.exception() is not None:
                        logger.error("Persisted delivery recovery failed", exc_info=task.exception())
                task.add_done_callback(recovered)
                return True
        if not clean_text and not images:
            return False
        claim = None
        if event_id:
            claim = self.runtime.event_deduplicator.claim(identity.platform, scope, event_id)
            if claim is None:
                emit(
                    "dispatch", "重複事件略過", status="skipped",
                    data={"platform": identity.platform, "conversation_key": conversation_key},
                )
                logger.info(
                    "忽略持久化去重命中的 %s 事件：%s",
                    identity.platform,
                    event_id,
                )
                return False
        # A transport may reuse a conversation key for multiple participants.
        # Never combine one authenticated sender's content with another's.
        key = (identity.key, conversation_key)
        batch = self._pending.get(key)
        if batch is None:
            batch = self._pending[key] = _PendingBatch(identity, options, on_delivered)
        if claim is not None:
            batch.claims.append(claim)
        if clean_text:
            batch.texts.append(clean_text)
        if images:
            batch.images.extend(images)
        # Bind transport effects to the newest event in this batch, not the
        # first event that happened to create the (potentially long-lived) worker.
        batch.identity = identity
        batch.delivery = options
        batch.on_delivered = on_delivered
        batch.revision += 1
        emit(
            "dispatch", "平台事件等待合併", status="started",
            data={"platform": identity.platform,
                  "conversation_key": conversation_key,
                  "text": text, "image_count": len(images or []),
                  "debounce_seconds": self.wait_seconds},
        )
        if key in self._tasks:
            return True

        async def worker() -> None:
            active_claims: list[EventClaim] = []
            try:
                while (pending := self._pending.get(key)) is not None:
                    version = pending.revision
                    await asyncio.sleep(self.wait_seconds)
                    if pending.revision != version:
                        continue
                    del self._pending[key]
                    active_claims = pending.claims
                    identity = pending.identity
                    texts, image_rows = pending.texts, pending.images
                    lock = self._locks.setdefault(conversation_key, asyncio.Lock())
                    async with lock:
                        combined_text = "\n".join(texts)
                        with turn(
                            platform=identity.platform,
                            conversation_key=conversation_key,
                            text=combined_text,
                            messages=texts,
                        ):
                            emit(
                                "dispatch", "合併訊息並進入處理", status="started",
                                data={"message_count": len(texts),
                                      "image_count": len(image_rows),
                                      "debounce_seconds": self.wait_seconds},
                            )
                            for message_index, message_text in enumerate(texts, 1):
                                emit(
                                    "message_received", f"第 {message_index} 則訊息",
                                    status="completed",
                                    data={"index": message_index, "text": message_text},
                                )
                            completed = await self.runtime.handle_message(
                                AdapterMessage(identity=identity, conversation_key=conversation_key,
                                               text=combined_text, images=tuple(image_rows),
                                               event_claims=tuple(active_claims)),
                                pending.delivery,
                            )
                            emit(
                                "dispatch", "本輪處理結果",
                                status="completed" if completed else "error",
                                data={"completed": completed},
                            )
                    for claim in active_claims:
                        if completed:
                            self.runtime.event_deduplicator.complete(claim)
                        else:
                            self.runtime.event_deduplicator.release(claim)
                    active_claims = []
                    if completed and pending.on_delivered is not None:
                        pending.on_delivered()
            except BaseException:
                for claim in active_claims:
                    self.runtime.event_deduplicator.release(claim)
                queued = self._pending.pop(key, None)
                if queued is not None:
                    for claim in queued.claims:
                        self.runtime.event_deduplicator.release(claim)
                raise
            finally:
                if self._tasks.get(key) is asyncio.current_task():
                    self._tasks.pop(key, None)

        self._tasks[key] = asyncio.create_task(worker())
        return True

    async def close(self) -> None:
        tasks = list(self._tasks.values()) + list(self._recoveries)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        for queued in self._pending.values():
            for claim in queued.claims:
                self.runtime.event_deduplicator.release(claim)
        self._pending.clear()
