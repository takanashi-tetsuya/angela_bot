"""Writes to long-term memory through a persistent queue.

Only the owner's own words go to Mem0 for fact extraction, with when and where
they were said; Angela's replies and the persona's fictional background never
do. Items wait in SQLite until Mem0 has taken them, are written in small batches
when no owner turn is running, are retried with backoff when Mem0 fails, and are
flushed when Angela shuts down.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import timedelta
from typing import Any

from angela.config import MemoryConfig
from angela.infra import clock
from angela.infra.db import Database
from angela.infra.slot import InferenceSlot

from .service import MemoryService

log = logging.getLogger(__name__)

RETRY_MINUTES = (1, 5, 15, 60, 180)


class MemoryWriter:
    def __init__(self, db: Database, memory: MemoryService, slot: InferenceSlot, config: MemoryConfig) -> None:
        self.db = db
        self.memory = memory
        self.slot = slot
        self.config = config
        self._wake = asyncio.Event()

    # ---- enqueue ------------------------------------------------------------
    def owner_said(self, text: str, platform: str, *, message_id: int | None = None) -> None:
        text = text.strip()
        if not text:
            return
        self._enqueue("owner_words", {"text": text, "platform": platform, "at": clock.iso(clock.utcnow()),
                                     "message_id": message_id})
        if self.pending_count() >= self.config.batch_size:
            self._wake.set()

    def fact(self, text: str, metadata: dict[str, str]) -> None:
        self._enqueue("fact", {"text": text.strip(), "metadata": metadata})
        self._wake.set()

    def _enqueue(self, kind: str, payload: dict[str, Any]) -> None:
        now = clock.iso(clock.utcnow())
        self.db.execute("INSERT INTO memory_queue (kind, payload, next_try_at, created_at) VALUES (?, ?, ?, ?)",
                        (kind, json.dumps(payload, ensure_ascii=False), now, now))

    def pending_count(self) -> int:
        row = self.db.one("SELECT COUNT(*) AS n FROM memory_queue WHERE status = 'pending'")
        return int(row["n"])

    # ---- writing --------------------------------------------------------------
    async def run(self) -> None:
        while True:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=max(5.0, self.config.batch_seconds / 3))
            except TimeoutError:
                pass
            self._wake.clear()
            if self._batch_ready():
                async with self.slot.background():
                    # Finish marking this batch before the shutdown flush selects pending rows.
                    batch = asyncio.create_task(self.write_due())
                    try:
                        await asyncio.shield(batch)
                    except asyncio.CancelledError:
                        await batch
                        raise

    def _batch_ready(self) -> bool:
        now = clock.utcnow()
        rows = self.db.all("SELECT kind, created_at FROM memory_queue WHERE status = 'pending' AND next_try_at <= ?",
                           (clock.iso(now),))
        if not rows:
            return False
        if any(row["kind"] == "fact" for row in rows) or len(rows) >= self.config.batch_size:
            return True
        oldest = min(clock.parse(row["created_at"]) for row in rows)
        return (now - oldest).total_seconds() >= self.config.batch_seconds

    async def write_due(self, *, everything: bool = False) -> int:
        """Write what is due now (or every pending item). Returns how many items were written."""
        written = 0
        cutoff = "9999" if everything else clock.iso(clock.utcnow())
        rows = self.db.all("SELECT * FROM memory_queue WHERE status = 'pending' AND next_try_at <= ? ORDER BY id",
                           (cutoff,))
        words = [row for row in rows if row["kind"] == "owner_words"]
        for start in range(0, len(words), self.config.batch_size):
            batch = words[start : start + self.config.batch_size]
            payloads = [json.loads(row["payload"]) for row in batch]
            messages = [{"role": "user", "content": p["text"]} for p in payloads]
            metadata = {"source": "owner_words", "said_from": payloads[0]["at"], "said_to": payloads[-1]["at"],
                        "platforms": ",".join(sorted({p["platform"] for p in payloads}))}
            # Batch provenance stays in storage. It never adds text to the normal chat prompt.
            ids = [str(p["message_id"]) for p in payloads if p.get("message_id")]
            if ids:
                metadata["source_message_ids"] = ",".join(ids)
            written += await self._attempt(batch, self.memory.ingest(messages, metadata))
        for row in (row for row in rows if row["kind"] == "fact"):
            payload = json.loads(row["payload"])
            metadata = payload.get("metadata") or {"source": payload["source"], "said_at": payload["at"]}
            written += await self._attempt([row], self.memory.remember(payload["text"], metadata))
        return written

    async def _attempt(self, rows, coroutine) -> int:
        ids = [row["id"] for row in rows]
        try:
            await coroutine
        except Exception as exc:  # noqa: BLE001 - kept for a later retry
            log.warning("memory write failed (%d item(s)): %s", len(ids), exc)
            for row in rows:
                attempts = row["attempts"] + 1
                if attempts > len(RETRY_MINUTES):
                    self.db.execute("UPDATE memory_queue SET status = 'failed', attempts = ?, last_error = ? WHERE id = ?",
                                    (attempts, str(exc)[:300], row["id"]))
                else:
                    retry = clock.utcnow() + timedelta(minutes=RETRY_MINUTES[attempts - 1])
                    self.db.execute("UPDATE memory_queue SET attempts = ?, last_error = ?, next_try_at = ? WHERE id = ?",
                                    (attempts, str(exc)[:300], clock.iso(retry), row["id"]))
            return 0
        done = clock.iso(clock.utcnow())
        for item_id in ids:
            self.db.execute("UPDATE memory_queue SET status = 'done', done_at = ? WHERE id = ?", (done, item_id))
        return len(ids)

    async def flush(self, timeout: float = 30.0) -> None:
        """At shutdown: write everything still pending, within the time allowed."""
        if not self.pending_count():
            return
        try:
            await asyncio.wait_for(self.write_due(everything=True), timeout)
        except TimeoutError:
            log.warning("memory flush timed out; %d item(s) stay queued for next start", self.pending_count())
