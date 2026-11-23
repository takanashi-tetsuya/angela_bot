from __future__ import annotations

import asyncio
import os
from collections.abc import Callable

from services.core.chatbot.event_dedup import EventClaim
from services.core.chatbot.runtime import AdapterRuntime, SendText, SetTyping
from packages.protocol.contracts.identity import PlatformIdentity
from services.core.chatbot.trace.live import emit, turn
from services.core.chatbot.utils.logger import setup_logger

logger = setup_logger(__name__)


class DebouncedDispatcher:
    """Merge rapid messages per conversation while serializing each identity."""

    def __init__(self, runtime: AdapterRuntime, wait_seconds: float | None = None):
        self.runtime = runtime
        self.wait_seconds = (
            float(os.getenv("BOT_DEBOUNCE_WAIT", "2.0"))
            if wait_seconds is None
            else wait_seconds
        )
        self._buffers: dict[str, list[str]] = {}
        self._images: dict[str, list[tuple[bytes, str]]] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._versions: dict[str, int] = {}
        self._claims: dict[str, list[EventClaim]] = {}
        self._recoveries: set[asyncio.Task] = set()
        self._delivery_callbacks: dict[str, tuple[SendText, Callable[[], None]]] = {}

    def submit(
        self,
        *,
        conversation_key: str,
        identity: PlatformIdentity,
        text: str,
        send_text: SendText,
        set_typing: SetTyping | None = None,
        images: list[tuple[bytes, str]] | None = None,
        event_id: str | None = None,
        event_scope: str | None = None,
        on_delivered: Callable[[], None] | None = None,
    ) -> bool:
        ledger = getattr(self.runtime, "delivery_ledger", None)
        if event_id and ledger is not None:
            previous = ledger.find([EventClaim(identity.platform, event_scope or conversation_key, event_id)])
            if previous is not None:
                async def recover() -> None:
                    lock = self._locks.setdefault(conversation_key, asyncio.Lock())
                    async with lock:
                        await self.runtime.process_message(
                            identity=identity, conversation_key=conversation_key,
                            text=text, send_text=send_text,
                            event_claims=[EventClaim(identity.platform, event_scope or conversation_key, event_id)],
                        )
                task = asyncio.create_task(recover())
                self._recoveries.add(task)
                def recovered(task: asyncio.Task) -> None:
                    self._recoveries.discard(task)
                    if not task.cancelled() and task.exception() is not None:
                        logger.error("Persisted delivery recovery failed", exc_info=task.exception())
                task.add_done_callback(recovered)
                return True
        if event_id:
            claim = self.runtime.event_deduplicator.claim(
                identity.platform,
                event_scope or conversation_key,
                event_id,
            )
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
            self._claims.setdefault(conversation_key, []).append(claim)
        if text.strip():
            self._buffers.setdefault(conversation_key, []).append(text.strip())
        if images:
            self._images.setdefault(conversation_key, []).extend(images)
        if on_delivered is not None:
            self._delivery_callbacks[conversation_key] = (send_text, on_delivered)
        self._versions[conversation_key] = self._versions.get(conversation_key, 0) + 1
        emit(
            "dispatch", "平台事件等待合併", status="started",
            data={"platform": identity.platform,
                  "conversation_key": conversation_key,
                  "text": text, "image_count": len(images or []),
                  "debounce_seconds": self.wait_seconds},
        )
        if conversation_key in self._tasks:
            return

        async def worker() -> None:
            active_claims: list[EventClaim] = []
            try:
                while self._buffers.get(conversation_key) or self._images.get(
                    conversation_key
                ):
                    version = self._versions[conversation_key]
                    await asyncio.sleep(self.wait_seconds)
                    if self._versions.get(conversation_key) != version:
                        continue
                    texts = self._buffers.pop(conversation_key, [])
                    image_rows = self._images.pop(conversation_key, [])
                    active_claims = self._claims.pop(conversation_key, [])
                    batch_sender, delivered = self._delivery_callbacks.pop(conversation_key, (send_text, None))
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
                            completed = await self.runtime.process_message(
                                identity=identity,
                                conversation_key=conversation_key,
                                text=combined_text,
                                images=image_rows,
                                send_text=batch_sender,
                                set_typing=set_typing,
                                **({"event_claims": active_claims} if ledger is not None else {}),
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
                    if completed and delivered is not None:
                        delivered()
            except BaseException:
                for claim in active_claims:
                    self.runtime.event_deduplicator.release(claim)
                for claim in self._claims.pop(conversation_key, []):
                    self.runtime.event_deduplicator.release(claim)
                raise
            finally:
                if self._tasks.get(conversation_key) is asyncio.current_task():
                    self._tasks.pop(conversation_key, None)
                    self._versions.pop(conversation_key, None)
                    self._delivery_callbacks.pop(conversation_key, None)

        self._tasks[conversation_key] = asyncio.create_task(worker())
        return True

    async def close(self) -> None:
        tasks = list(self._tasks.values()) + list(self._recoveries)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._buffers.clear()
        self._images.clear()
        for claims in self._claims.values():
            for claim in claims:
                self.runtime.event_deduplicator.release(claim)
        self._claims.clear()
        self._versions.clear()
        self._delivery_callbacks.clear()
