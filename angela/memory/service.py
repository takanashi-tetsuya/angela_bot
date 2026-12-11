"""Long-term memory about the owner, kept by Mem0.

Mem0 extracts facts from finished exchanges, merges or updates them, and
answers similarity searches. Angela keeps no other long-term memory store.
"""
from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from angela.config import Config

log = logging.getLogger(__name__)

OWNER = "owner"


@dataclass(frozen=True, slots=True)
class MemoryItem:
    id: str
    text: str
    score: float | None = None
    updated_at: str = ""


class MemoryService(Protocol):
    async def search(self, query: str, limit: int) -> list[MemoryItem]: ...

    async def list(self, limit: int = 100) -> list[MemoryItem]: ...

    async def ingest(self, messages: list[dict[str, str]]) -> None:
        """Let the memory model extract and merge facts from a finished exchange."""

    async def remember(self, fact: str) -> None:
        """Store a fact the owner or Angela stated explicitly."""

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

    async def search(self, query: str, limit: int) -> list[MemoryItem]:
        if not query.strip() or limit <= 0:
            return []
        result = await asyncio.to_thread(
            self._memory.search, query, top_k=limit, filters={"user_id": OWNER}, threshold=self._min_score
        )
        return _items(result)

    async def list(self, limit: int = 100) -> list[MemoryItem]:
        result = await asyncio.to_thread(self._memory.get_all, filters={"user_id": OWNER}, top_k=limit)
        return _items(result)

    async def ingest(self, messages: list[dict[str, str]]) -> None:
        async with self._lock:
            await asyncio.to_thread(self._memory.add, messages, user_id=OWNER)

    async def remember(self, fact: str) -> None:
        async with self._lock:
            await asyncio.to_thread(self._memory.add, [{"role": "user", "content": fact}], user_id=OWNER)

    async def forget(self, memory_id: str) -> bool:
        async with self._lock:
            try:
                await asyncio.to_thread(self._memory.delete, memory_id)
            except Exception as exc:  # mem0 raises plain exceptions for unknown ids
                log.info("forget %s failed: %s", memory_id, exc)
                return False
        return True
