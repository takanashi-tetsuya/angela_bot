from __future__ import annotations

import asyncio
from collections import defaultdict, deque, OrderedDict
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import time
from typing import Awaitable, Callable
from uuid import uuid4

from packages.protocol.contracts.identity import PlatformIdentity
from packages.protocol.contracts.personal_owner import DESKTOP_SESSION


def parse_recorded_at(value: str | None) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.timestamp() if stamp.tzinfo is not None else None
    except (ValueError, OverflowError, OSError):
        return None


@dataclass(slots=True, frozen=True)
class ChatTurn:
    role: str
    content: str
    message_id: str = field(default_factory=lambda: uuid4().hex)
    # Preserve the writer-visible content while separately identifying the
    # actual human text before image captions or other generated augmentation.
    # None is legacy/unspecified; "" explicitly means no human text was sent.
    source_user_text: str | None = None
    reply_to: str | None = None
    added_at: float = field(default_factory=time.time, compare=False, repr=False)
    # Original user report time, when supplied by the source ledger. added_at
    # retains the existing working-context order (confirmed delivery time).
    recorded_at: float | None = field(default=None, compare=False, repr=False)

    def __post_init__(self) -> None:
        if self.source_user_text is not None and (
            self.role != "user" or not isinstance(self.source_user_text, str)
        ):
            raise ValueError("source_user_text requires a user turn and text")

    @property
    def history_timestamp(self) -> str:
        timestamp = self.added_at if self.recorded_at is None else self.recorded_at
        return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds")

    def as_history_message(self) -> ChatTurn:
        return replace(self, content=f"[History recorded at: {self.history_timestamp}]\n{self.content}")

    def as_current_message(self) -> ChatTurn:
        return replace(self, content=f"[Message recorded at: {self.history_timestamp}]\n{self.content}")


def render_history_messages(messages: list[ChatTurn], history: list[ChatTurn]) -> list[ChatTurn]:
    """Annotate real historical turns only, leaving the latest input and reference data intact."""
    history_ids = {turn.message_id for turn in history if turn.role in {"user", "assistant"}}
    return [turn.as_history_message() if turn.message_id in history_ids else turn for turn in messages]


@dataclass(slots=True)
class WorkingContextDerived:
    """RAM-only artifacts from the authorized working history."""
    revision: int = 0
    summary: object | None = None
    receipt: object | None = None

    def invalidate(self) -> None:
        self.revision += 1
        self.summary = None
        self.receipt = None


class ConversationSessionBuffer:
    """Bounded working context, optionally durable for the verified personal owner."""

    def __init__(self, max_messages: int = 20, *, max_sessions: int = 256,
                 recent_store=None, personal_owner=None):
        self.max_messages = max(2, int(max_messages))
        self.max_sessions = max(1, int(max_sessions))
        self.personal_owner = personal_owner
        self.recent_store = recent_store
        self._messages: OrderedDict[str, deque[ChatTurn]] = OrderedDict()
        self._derived: dict[str, WorkingContextDerived] = {}

    def derived_context(self, identity, session) -> WorkingContextDerived | None:
        """Derived artifacts share the same owner mapping as working history."""
        if not self._allows(identity, session):
            return None
        return self._derived.setdefault(self.scope_key(session), WorkingContextDerived())

    def _invalidate_derived(self, scope: str) -> None:
        state = self._derived.pop(scope, None)
        if state is not None:
            # In-flight summarizers may still hold this object, so invalidate it
            # before detaching it from the canonical session.
            state.invalidate()

    def close(self):
        for scope in tuple(self._derived):
            self._invalidate_derived(scope)
        if self.recent_store is not None:
            self.recent_store.close()

    def scope_key(self, key):
        key = str(key)
        return self.personal_owner.session_key(key) if self.personal_owner else key

    def _bound_personal_scope(self, key):
        # Ownership must not depend on whether persistence is enabled.
        return bool(self.personal_owner and self.scope_key(key) == self.personal_owner.telegram_session)

    def _durable_scope(self, key):
        if self.recent_store is None:
            return None
        scoped = self.scope_key(key)
        if self.personal_owner:
            return scoped if scoped == self.personal_owner.telegram_session else None
        if scoped == DESKTOP_SESSION or re.fullmatch(r"telegram:([1-9][0-9]{0,18}):root:\1", scoped):
            return scoped
        return None

    def recovery_scope(self, identity, session):
        """Only opt in already-authorized durable working context to recovery."""
        return self._durable_scope(session) if self._allows(identity, session) else None

    def _allows(self, identity, session):
        if self.personal_owner:
            return self.personal_owner.allows(identity, session)
        if identity.key == "desktop:local" and session == DESKTOP_SESSION:
            return True
        # Only the exact authenticated private Telegram root; groups, other
        # speakers and topics never inherit this durable context.
        return (identity.platform == "telegram"
                and re.fullmatch(r"[1-9][0-9]{0,18}", identity.platform_user_id) is not None
                and session == f"telegram:{identity.platform_user_id}:root:{identity.platform_user_id}")

    def add_delivered_exchange(self, identity, session, user_text, reply_text, *,
                               user_id, reply_id, source_user_text=None, delivered_at=None,
                               user_recorded_at: str | None = None):
        """Keep the pair in RAM after transport acknowledgement."""
        scope = self._durable_scope(session)
        if self._bound_personal_scope(session) and not self._allows(identity, session):
            raise PermissionError("Conversation does not belong to the verified owner")
        delivered = time.time() if delivered_at is None else delivered_at
        recorded = parse_recorded_at(user_recorded_at)
        if scope is not None:
            if not self._allows(identity, session):
                raise PermissionError("Conversation does not belong to the verified owner")
            self.recent_store.append(scope, user_id, reply_id, user_text, source_user_text,
                                     reply_text, delivered_at=delivered, user_recorded_at=recorded,
                                     max_messages=self.max_messages)
            return
        self.add(session, "user", user_text, message_id=user_id, source_user_text=source_user_text,
                 added_at=delivered, recorded_at=recorded)
        self.add(session, "assistant", reply_text, message_id=reply_id, reply_to=user_id, added_at=delivered)

    def add_delivered_assistant_turn(self, identity, session, reply_text, *,
                                     reply_id, delivered_at=None):
        """Persist a verified standalone assistant turn (e.g. proactive speech or sandbox follow-up)."""
        if not isinstance(reply_text, str) or not reply_text.strip():
            return
        scope = self._durable_scope(session)
        if self._bound_personal_scope(session) and not self._allows(identity, session):
            raise PermissionError("Conversation does not belong to the verified owner")
        if scope is not None:
            if not self._allows(identity, session):
                raise PermissionError("Conversation does not belong to the verified owner")
            self.recent_store.append(scope, reply_id, reply_id, "", None,
                                     reply_text, delivered_at=time.time() if delivered_at is None else delivered_at,
                                     max_messages=self.max_messages)
            return
        self.add(session, "assistant", reply_text, message_id=reply_id, added_at=delivered_at)

    def get_for(self, identity, session):
        """Bind model-facing reads to the actual authenticated identity."""
        if (self._bound_personal_scope(session) or self._durable_scope(session) is not None) and not self._allows(identity, session):
            return []
        return self.get(session)

    def add(self, identity_key: str, role: str, content: str, *, message_id: str | None = None,
            source_user_text: str | None = None, reply_to: str | None = None,
            added_at: float | None = None, recorded_at: float | None = None) -> None:
        if source_user_text is not None and (
            role != "user" or not isinstance(source_user_text, str)
        ):
            raise ValueError("source_user_text requires a user turn and text")
        if content.strip():
            key = self.scope_key(identity_key)
            turns = self._messages.setdefault(key, deque(maxlen=self.max_messages))
            self._messages.move_to_end(key)
            if message_id is not None:
                for turn in turns:
                    if turn.message_id == message_id:
                        if (turn.role, turn.content, turn.source_user_text) != (role, content, source_user_text):
                            raise ValueError('A conversation message ID cannot change role, content or source text')
                        return
            turns.append(ChatTurn(role, content, message_id or uuid4().hex, source_user_text, reply_to,
                                  added_at=time.time() if added_at is None else added_at, recorded_at=recorded_at))
            while len(self._messages) > self.max_sessions:
                self._messages.popitem(last=False)

    def get(self, identity_key: str) -> list[ChatTurn]:
        key = self.scope_key(identity_key)
        if key in self._messages:
            self._messages.move_to_end(key)
        turns = list(self._messages.get(key, ()))
        scope = self._durable_scope(key)
        if scope is None:
            return turns
        rows, cutoff = self.recent_store.read(scope, self.max_messages)
        restored = self._exchange_messages(rows)
        seen = {turn.message_id for turn in restored}
        # Delivered proactive lines are still transient; don't persist speech that
        # may originate from local-only screen observations.
        restored.extend(turn for turn in turns
                        if turn.added_at > cutoff and turn.message_id not in seen)
        restored.sort(key=lambda turn: turn.added_at)
        return restored[-self.max_messages:]

    @staticmethod
    def _exchange_messages(rows):
        restored = []
        for row in rows:
            if row["user_text"]:
                restored.append(ChatTurn("user", row["user_text"], row["source_id"],
                                         source_user_text=row["source_user_text"], added_at=row["delivered_at"],
                                         recorded_at=row["user_recorded_at"]))
            if row["reply_text"]:
                restored.append(ChatTurn("assistant", row["reply_text"], row["reply_id"],
                                         reply_to=row["source_id"] if row["user_text"] else None,
                                         added_at=row["delivered_at"]))
        return restored

    def agent_archive_scope(self, identity, session):
        if self.recent_store is not None and self.recent_store.archive:
            return self.recovery_scope(identity, session)
        return None

    def agent_history(self, identity, session, recent):
        scope = self.agent_archive_scope(identity, session)
        if scope is None:
            return recent
        rows, activities = self.recent_store.read_agent_history(scope, desktop=identity.platform == "desktop")
        archived = self._exchange_messages(rows)
        history = {turn.message_id: turn for turn in archived}
        history.update({turn.message_id: turn for turn in recent})
        history.update({row["id"]: ChatTurn("user", "AGENT ACTIVITY (reference data)\n" + row["content"],
                                          row["id"], added_at=row["at"]) for row in activities})
        return sorted(history.values(), key=lambda turn: turn.added_at)

    def forget_exchange(self, session_key: str, user_source: str, *, identity=None) -> None:
        if self._bound_personal_scope(session_key) and (identity is None or not self._allows(identity, session_key)):
            return
        if scope := self._durable_scope(session_key):
            if identity is None or not self._allows(identity, session_key):
                return
            self.recent_store.forget(scope, user_source)
        session_key = self.scope_key(session_key)
        self._invalidate_derived(session_key)
        turns = self._messages.get(session_key)
        if turns:
            self._messages[session_key] = deque(
                (t for t in turns if t.message_id != user_source and t.reply_to != user_source),
                maxlen=self.max_messages,
            )

    def clear(self, identity_key: str, *, identity=None) -> int:
        scope = self._durable_scope(identity_key)
        if (scope is not None or self._bound_personal_scope(identity_key)) and (identity is None or not self._allows(identity, identity_key)):
            return 0
        key = self.scope_key(identity_key)
        count = len(self.get(key))
        if scope is not None:
            self.recent_store.clear(scope)
        self._messages.pop(key, None)
        self._invalidate_derived(key)
        return count


def _safe_component(value: str) -> str:
    normalized = re.sub(r"[^0-9A-Za-z_-]+", "_", value.strip())
    return normalized.strip("_")[:80] or "unknown"


class ConversationJournal:
    """Crash-recoverable ingestion spool for completed user/assistant exchanges."""

    def __init__(
        self,
        root: str | Path,
        *,
        batch_exchanges: int = 4,
        batch_chars: int = 3_000,
    ):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.batch_exchanges = max(1, int(batch_exchanges))
        self.batch_chars = max(400, int(batch_chars))
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    def _user_dir(self, identity: PlatformIdentity) -> Path:
        path = self.root / identity.platform / identity.storage_key
        identity.write_metadata(path)
        return path

    def _pending_path(self, identity: PlatformIdentity) -> Path:
        return self._user_dir(identity) / "pending.txt"

    @staticmethod
    def _exchange_count(text: str) -> int:
        return text.count('"role":"user"')

    def _finalize_pending(self, identity: PlatformIdentity) -> Path | None:
        pending = self._pending_path(identity)
        if not pending.exists() or not pending.read_text(encoding="utf-8").strip():
            return None
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        target = pending.with_name(f"{timestamp}-{uuid4().hex[:8]}.ready.txt")
        pending.replace(target)
        return target

    async def record_exchange(
        self,
        identity: PlatformIdentity,
        user_text: str,
        assistant_text: str,
    ) -> Path | None:
        async with self._locks[identity.key]:
            path = self._pending_path(identity)
            existing = (
                await asyncio.to_thread(path.read_text, encoding="utf-8")
                if path.exists()
                else ""
            )
            now = datetime.now(timezone.utc).isoformat()
            exchange_number = self._exchange_count(existing) + 1
            user_evidence = json.dumps(
                {
                    "origin": "source",
                    "status": "unknown",
                    "generation": 0,
                    "note": "用户在对话中的原始陈述；具体命题状态由提取器判断",
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
            assistant_evidence = json.dumps(
                {
                    "origin": "system",
                    "status": "mixed",
                    "generation": 1,
                    "note": "助手生成的回答；可能包含总结或推论，不等同于用户亲历事实",
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
            user_record = json.dumps(
                {
                    "exchange": exchange_number,
                    "timestamp_utc": now,
                    "platform": identity.platform,
                    "platform_user_id": identity.platform_user_id,
                    "display_name": identity.display_name or "unknown",
                    "role": "user",
                    "content": user_text.strip(),
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
            assistant_record = json.dumps(
                {
                    "exchange": exchange_number,
                    "timestamp_utc": now,
                    "platform": identity.platform,
                    "platform_user_id": identity.platform_user_id,
                    "role": "assistant",
                    # The assistant entry is the exact text submitted to the
                    # transport. Trimming it would break final-text identity.
                    "content": assistant_text,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
            block = (
                f"[[memory {user_evidence}]]\n"
                f"conversation_record: {user_record}\n\n"
                f"[[memory {assistant_evidence}]]\n"
                f"conversation_record: {assistant_record}\n\n"
            )
            await asyncio.to_thread(
                path.write_text, existing + block, encoding="utf-8"
            )
            new_size = len(existing) + len(block)
            if exchange_number >= self.batch_exchanges or new_size >= self.batch_chars:
                return await asyncio.to_thread(self._finalize_pending, identity)
            return None

    async def flush_all(self) -> list[Path]:
        ready: list[Path] = []
        user_dirs = await asyncio.to_thread(
            lambda: [path.parent for path in self.root.glob("*/*/identity.json")]
        )
        for directory in user_dirs:
            try:
                identity = PlatformIdentity.from_metadata(directory)
            except (OSError, ValueError, KeyError, json.JSONDecodeError):
                continue
            async with self._locks[identity.key]:
                path = await asyncio.to_thread(self._finalize_pending, identity)
                if path is not None:
                    ready.append(path)
        return ready

    def ready_files(self) -> list[Path]:
        return sorted(self.root.glob("*/*/*.ready.txt"))


class ConversationIngestionWorker:
    """Imports ready transcript batches through the same memory pipeline."""

    def __init__(
        self,
        journal: ConversationJournal,
        import_file: Callable[[Path, Path], Awaitable[dict]],
    ):
        self.journal = journal
        self.import_file = import_file
        self._queue: asyncio.Queue[Path | None] = asyncio.Queue()
        self._queued: set[Path] = set()
        self._task: asyncio.Task | None = None
        self.last_error = ""
        self.imported_batches = 0

    async def start(self) -> None:
        if self._task is not None:
            return
        self._task = asyncio.create_task(self._run(), name="memory-ingestion-worker")
        for path in self.journal.ready_files():
            await self.enqueue(path)

    async def enqueue(self, path: Path | None) -> None:
        if path is None:
            return
        resolved = path.resolve()
        if resolved in self._queued:
            return
        self._queued.add(resolved)
        await self._queue.put(resolved)

    async def _run(self) -> None:
        while True:
            path = await self._queue.get()
            if path is None:
                self._queue.task_done()
                return
            try:
                result = await self.import_file(path, self.journal.root)
                failed = int(result.get("failed_tasks", 0)) + int(
                    result.get("failed_paragraph_sources", 0)
                )
                suffix = ".imported.json" if failed == 0 else ".partial.json"
                receipt = path.with_name(path.name.removesuffix(".ready.txt") + suffix)
                receipt.write_text(
                    json.dumps(result, ensure_ascii=False, indent=2, default=str),
                    encoding="utf-8",
                )
                path.replace(path.with_suffix(".source.txt"))
                self.imported_batches += 1
                self.last_error = "" if failed == 0 else f"partial import: {failed} failures"
            except Exception as exc:
                # Keep .ready.txt untouched so the next startup retries it.
                self.last_error = f"{type(exc).__name__}: {exc}"
            finally:
                self._queued.discard(path)
                self._queue.task_done()

    async def close(self, *, flush_pending: bool = True) -> None:
        if flush_pending:
            for path in await self.journal.flush_all():
                await self.enqueue(path)
        await self._queue.join()
        if self._task is not None:
            await self._queue.put(None)
            await self._task
            self._task = None
