"""Authenticated operator operations. The worker interface never exposes these capabilities."""
import asyncio
from contextlib import closing
from hashlib import sha256
import json
import sqlite3
import time
from uuid import uuid4

from .ipc import OWNER
from .planner import plan


class Control:
    def __init__(self, store, notes, scheduler, directory):
        self.store = store
        self.notes = notes
        self.scheduler = scheduler
        self.dispatcher = scheduler.dispatcher
        self._mutation = asyncio.Lock()
        self._retry_fences_at = 0
        self.delivery = directory / "desktop-delivery.sqlite"
        with closing(sqlite3.connect(self.delivery)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS cursor (owner TEXT PRIMARY KEY, seq INTEGER NOT NULL)")
        self.delivery.chmod(0o600)

    def _cursor(self, sequence=None):
        with closing(sqlite3.connect(self.delivery)) as db, db:
            if sequence is not None:
                if type(sequence) is not int or not 0 < sequence < 2**63:
                    raise ValueError("Invalid delivery acknowledgement")
                db.execute("INSERT INTO cursor VALUES (?,?) ON CONFLICT(owner) DO UPDATE SET seq=max(seq,excluded.seq)",
                           (OWNER, sequence))
            row = db.execute("SELECT seq FROM cursor WHERE owner=?", (OWNER,)).fetchone()
            return row[0] if row else 0

    def _create(self, goal, grants, ttl=86400, request_id=None, **settings):
        if request_id is None:
            request_id = uuid4().hex
        submitted = json.dumps([goal, grants, ttl, settings], ensure_ascii=False, sort_keys=True,
                               allow_nan=False, separators=(",", ":")).encode()
        fingerprint = sha256(submitted).hexdigest()
        task_id = self.store.find_submission(OWNER, request_id, fingerprint)
        if task_id is None:
            task_id = self._new_task(goal, grants, ttl, request_id, fingerprint, settings)
        task = self.store.get(OWNER, task_id)
        self.notes.register_task(OWNER, task_id, task["created_at"])
        self.scheduler.wakeup.notify()
        return {"task_id": task_id, "steps": len(task["steps"]), "request_id": request_id}

    def _new_task(self, goal, grants, ttl, request_id, fingerprint, settings):
        if type(ttl) is not int or not 1 <= ttl <= 365 * 86400:
            raise ValueError("Grant lifetime must be 1 second to 365 days")
        if set(settings) - {"priority","interval_seconds","event_key","next_wake","max_runs","max_tokens",
                            "deadline_seconds","dependencies","notification_interval","use_model","condition","remember_result"}:
            raise ValueError("Unknown task setting")
        steps = plan(goal, grants)
        if settings.get("use_model"):
            from services.tool_gateway.draft_model import configured
            if not configured() or not any(s["role"] == "coding" and s["tool"] == "read_file" and
                    s["arguments"]["path"].endswith(".py") for s in steps):
                raise ValueError("Model drafts need a configured local server and an explicitly reviewed Python file")
        return self.store.create(OWNER, goal, steps, expires_at=time.time() + ttl, scope=grants,
                                 request_id=request_id, request_fingerprint=fingerprint, **settings)

    async def _change(self, op, task_id):
        async with self._mutation:
            task = self.store.get(OWNER, task_id)
            if op == "resume":
                self.store.prepare_resume(OWNER, task_id)
                await self.dispatcher.register(task)
                await self.dispatcher.admin("resume", task_id)
                self.store.resume(OWNER, task_id)
            else:
                getattr(self.store, op)(OWNER, task_id)
                await self.scheduler.stop_task(task_id)
                await self.dispatcher.admin("suspend" if op == "pause" else "revoke", task_id)
            self.scheduler.wakeup.notify()
            return {"task_id": task_id, "state": self.store.get(OWNER, task_id)["state"]}

    async def drain_fences(self):
        if time.monotonic() < self._retry_fences_at:
            return
        async with self._mutation:
            for fence in self.store.pending_fences(OWNER):
                try:
                    await self.dispatcher.admin(fence["action"], fence["task_id"])
                except (OSError, ValueError):
                    self._retry_fences_at = time.monotonic() + 3
                    return
                self.store.acknowledge_fence(fence["task_id"], fence["version"])

    def _decision(self, approved, task_id, execution_id, request_id):
        claim = self.store.approval(OWNER, task_id, execution_id, approved, request_id=request_id)
        self.scheduler.enqueue(claim)
        return {"task_id": task_id, "decision": "approved" if approved else "denied"}

    def _feed(self, after=None):
        cursor = self._cursor() if after is None else after
        rows = self.store.events(OWNER, cursor, limit=16)
        feed = []
        for row in rows:
            data = row["payload"]
            payload = {"sequence": row["id"], "task_id": row["task_id"], "message": data["message"][:1500],
                       "notify": row["notify"]}
            if row["type"] == "agent.awaiting_approval":
                task = self.store.get(OWNER, row["task_id"])
                current = next((s for s in task["steps"] if s["execution_id"] == data.get("execution_id")
                                and s["status"] == "awaiting_approval"), None)
                if current and task["state"] == "awaiting_approval" and current["preview"] == data.get("preview"):
                    payload.update(execution_id=current["execution_id"], preview=current["preview"])
                else:
                    continue
            feed.append({"type": row["type"], "payload": payload})
        return {"cursor": rows[-1]["id"] if rows else cursor, "events": feed}

    def pending(self, after=""):
        return self.store.pending_approvals(OWNER, after=after, limit=16)

    async def handle(self, op, args):
        if not isinstance(op, str) or not isinstance(args, dict):
            raise ValueError("Expected a named operator request")
        if op == "create":
            return self._create(**args)
        if op in {"pause","resume","cancel"}:
            return await self._change(op, **args)
        if op in {"approve","deny"}:
            return self._decision(op == "approve", **args)
        reads = {"list": self.store.list, "show": self.store.get, "events": self.store.events}
        if op in reads:
            return reads[op](OWNER, **args)
        if op == "wake":
            count = self.store.wake(OWNER, **args)
            self.scheduler.wakeup.notify()
            return {"woken": count}
        if op == "feed":
            return self._feed(**args)
        if op == "pending":
            return self.pending(**args)
        if op == "receipt" and set(args) == {"task_id", "execution_id"}:
            self.store.get(OWNER, args["task_id"])
            return await self.dispatcher.admin("inspect", args["task_id"], args["execution_id"])
        if op == "ack":
            return self._cursor(**args)
        if op in {"notes", "feedback", "remember", "recall"}:
            self.store.get(OWNER, args["task_id"])
            method = self.notes.list if op == "notes" else getattr(self.notes, op)
            return await asyncio.to_thread(method, OWNER, **args)
        raise ValueError("Unknown operator request")
