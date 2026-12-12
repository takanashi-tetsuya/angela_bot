"""Long-term memory about the owner, kept by Mem0.

Mem0 extracts facts from the owner's own words, merges or updates them (keeping
its own revision history), and answers similarity searches. Writes go through
``MemoryWriter``'s persistent queue. Short always-visible notes live in ``notes``.
"""
from __future__ import annotations

import asyncio
import logging
import os
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from angela.config import Config
from angela.infra.logging import log_request

log = logging.getLogger(__name__)

OWNER = "owner"


@dataclass(frozen=True, slots=True)
class MemoryItem:
    id: str
    text: str
    score: float | None = None
    updated_at: str = ""
    source_ids: tuple[int, ...] = ()


class MemoryService(Protocol):
    async def close(self) -> None: ...

    async def search(self, query: str, limit: int) -> list[MemoryItem]: ...

    async def list(self, limit: int = 100) -> list[MemoryItem]: ...

    async def ingest(self, messages: list[dict[str, str]], metadata: dict[str, Any] | None = None) -> None:
        """Let the memory model extract and merge facts from the owner's own words."""

    async def remember(self, fact: str, metadata: dict[str, Any] | None = None) -> None:
        """Store one fact the owner stated or asked Angela to keep."""

    async def forget(self, memory_id: str) -> bool: ...


def _items(result: Any) -> list[MemoryItem]:
    rows = result.get("results", []) if isinstance(result, dict) else result or []
    items = []
    for row in rows:
        items.append(
            MemoryItem(
                id=str(row.get("id", "")),
                text=str(row.get("memory", "")),
                score=row.get("score"),
                source_ids=tuple(int(i) for i in str((row.get("metadata") or {}).get("source_message_ids", "")).split(",")
                                 if i.isdecimal() and len(i) < 19),
                updated_at=str(row.get("updated_at") or row.get("created_at") or ""),
            )
        )
    return items


class Mem0Memory:
    def __init__(self, config: Config) -> None:
        os.environ.setdefault("MEM0_TELEMETRY", "False")
        from mem0 import Memory  # imported late: heavy, and telemetry must be off first

        directory: Path = config.data_dir / "memory"
        directory.mkdir(parents=True, exist_ok=True)
        route = config.models.chain("memory")[0]
        embedder = config.memory.embedder
        self._memory = Memory.from_config(
            {
                "vector_store": {
                    "provider": "qdrant",
                    "config": {
                        "collection_name": "angela",
                        "path": str(directory / "qdrant"),
                        "on_disk": True,
                        "embedding_model_dims": embedder.dims,
                    },
                },
                "llm": {
                    "provider": "openai",
                    "config": {
                        "model": route.model,
                        "api_key": route.api_key or "unused",
                        "openai_base_url": route.base_url,
                        "temperature": 0,
                    },
                },
                "embedder": {
                    "provider": "openai",
                    "config": {
                        "model": embedder.model,
                        "api_key": embedder.api_key or "unused",
                        "openai_base_url": embedder.base_url,
                        "embedding_dims": embedder.dims,
                    },
                },
                "history_db_path": str(directory / "history.sqlite"),
            }
        )
        self._min_score = config.memory.min_score
        self._lock = asyncio.Lock()  # embedded Qdrant is single-writer
        self._inflight: set[asyncio.Task] = set()
        self._resources = ExitStack()
        # Mem0 2.2.1 closes only its SQLite history. Qdrant owns a separate file lock.
        self._resources.callback(self._memory.vector_store.client.close)
        self._resources.callback(self._memory.close)
        for provider in (self._memory.llm, self._memory.embedding_model):
            client = provider.client
            if config.logging.api_requests:
                from openai import DefaultHttpxClient

                http = DefaultHttpxClient(event_hooks={"request": [log_request]})
                provider.client = client.with_options(http_client=http)
                client.close()
            self._resources.callback(provider.client.close)

    async def _call(self, fn, *args, **kwargs):
        # Cancelling the caller cannot stop synchronous Mem0 work in a thread.
        task = asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs))
        self._inflight.add(task)
        task.add_done_callback(self._inflight.discard)
        return await asyncio.shield(task)

    async def close(self) -> None:
        await asyncio.gather(*self._inflight, return_exceptions=True)
        self._resources.close()

    async def search(self, query: str, limit: int) -> list[MemoryItem]:
        if not query.strip() or limit <= 0:
            return []
        result = await self._call(
            self._memory.search, query, top_k=limit, filters={"user_id": OWNER}, threshold=self._min_score
        )
        return _items(result)

    async def list(self, limit: int = 100) -> list[MemoryItem]:
        result = await self._call(self._memory.get_all, filters={"user_id": OWNER}, top_k=limit)
        return _items(result)

    async def ingest(self, messages: list[dict[str, str]], metadata: dict[str, Any] | None = None) -> None:
        async with self._lock:
            await self._call(self._memory.add, messages, user_id=OWNER, metadata=metadata or None)

    async def remember(self, fact: str, metadata: dict[str, Any] | None = None) -> None:
        async with self._lock:
            await self._call(self._memory.add, [{"role": "user", "content": fact}], user_id=OWNER,
                             metadata=metadata or None)

    async def forget(self, memory_id: str) -> bool:
        async with self._lock:
            try:
                await self._call(self._memory.delete, memory_id)
            except Exception as exc:  # mem0 raises plain exceptions for unknown ids
                log.info("forget %s failed: %s", memory_id, exc)
                return False
        return True
