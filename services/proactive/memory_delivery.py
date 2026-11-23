"""Deliver opted-in, verified receipts from the scheduler's persistent queue to SENNMEM."""
import asyncio
import logging
import time


class MemoryDelivery:
    def __init__(self, store, notes, owner):
        self.store = store
        self.notes = notes
        self.owner = owner
        self.retry_at = 0

    async def flush(self):
        if time.monotonic() < self.retry_at:
            return
        for item in self.store.pending_memories(self.owner, limit=4):
            task_id, note_id = item["task_id"], item["note_id"]
            try:
                await asyncio.to_thread(self.notes.remember, self.owner, task_id, note_id)
                self.store.acknowledge_memory(self.owner, task_id, note_id)
            except Exception as exc:
                # Leave the entry durable if either database is temporarily unavailable.
                logging.getLogger(__name__).warning("Experience delivery deferred for task %s (%s)",
                                                    task_id, type(exc).__name__)
                self.retry_at = time.monotonic() + 30
                return
