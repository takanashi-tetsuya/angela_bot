"""What the model sees of the conversation, sized in tokens against the real context window.

The prompt is the system prompt (with the summary of older conversation), the raw
messages since that summary, and the current turn. Recent turns also show their tool
calls and results again. When the prompt passes ``compact_at`` of the window, older
messages are folded into a new summary, which is stored; the raw messages stay in
the database and the model can still find them with ``search_history``.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from angela.config import ConversationConfig
from angela.infra import clock
from angela.infra.db import Database
from angela.llm import LLM, LLMError

from .events import EventStore
from .history import History, Row

log = logging.getLogger(__name__)

# Above this share of the window, old tool results inside a running turn are shortened.
TRIM_AT = 0.85
TRIMMED = "[shortened to keep the conversation within the context window; the full result is in the event log]"

SUMMARIZE = """You maintain the running summary of a long conversation between the owner and their assistant, Angela.
Merge the earlier summary (if any) and the new messages below into one updated summary, written in English.
Keep: facts the owner stated, decisions, promises and open tasks (who owes what, by when), preferences, ongoing topics,
and the emotional tone where it matters. Mark clearly what the owner said versus what Angela guessed.
Drop small talk that no longer matters. Use short bullet points, at most about {words} words. Output only the summary."""


@dataclass(frozen=True, slots=True)
class Summary:
    upto: int
    text: str


class ContextManager:
    def __init__(self, db: Database, llm: LLM, history: History, events: EventStore,
                 config: ConversationConfig, zone) -> None:
        self.db = db
        self.llm = llm
        self.history = history
        self.events = events
        self.config = config
        self.zone = zone

    # ---- reading ----------------------------------------------------------
    def summary(self) -> Summary | None:
        row = self.db.one("SELECT upto_message_id, text FROM summaries ORDER BY id DESC LIMIT 1")
        if row is None or int(row["upto_message_id"]) <= self.history.floor():
            return None  # /clear came after it
        return Summary(int(row["upto_message_id"]), row["text"])

    def _raw(self, before: int | None) -> list[Row]:
        summary = self.summary()
        start = max(self.history.floor(), summary.upto if summary else 0)
        return self.history.rows(start, before)

    def conversation(self, before: int | None = None) -> tuple[str, list[dict[str, Any]]]:
        """The summary text and the messages since it, with recent tool work shown again."""
        summary = self.summary()
        rows = self._raw(before)
        newest_turns = [row.turn_id for row in reversed(rows) if row.message.role == "assistant" and row.turn_id]
        keep = set(list(dict.fromkeys(newest_turns))[: self.config.tool_trace_turns])
        messages: list[dict[str, Any]] = []
        for row in rows:
            item = row.message
            if item.role == "assistant" and row.turn_id in keep:
                messages.extend(self.events.trace(row.turn_id))
            stamp = item.at.astimezone(self.zone).strftime("%m-%d %H:%M")
            prefix = f"[{stamp} via {item.platform}] " if item.role == "user" else ""
            messages.append({"role": item.role, "content": prefix + item.text})
        return (summary.text if summary else ""), messages

    # ---- sizing -----------------------------------------------------------
    def window(self) -> int:
        return self.llm.context_window("chat")

    async def build(self, system: Callable[[str], str], current: list[dict[str, Any]],
                    tools: list[dict[str, Any]], *, before: int | None = None) -> list[dict[str, Any]]:
        """System prompt, conversation and current messages, compacted first when they would not fit."""
        limit = int(self.window() * self.config.compact_at)
        for attempt in range(3):
            summary, conversation = self.conversation(before)
            messages = [{"role": "system", "content": system(summary)}, *conversation, *current]
            if await self.llm.count_tokens("chat", messages, tools) <= limit or attempt == 2:
                return messages
            if not await self.compact(before, keep=self.config.keep_recent_messages if attempt == 0 else 2):
                return messages
        return messages

    async def fit(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Inside a running turn: shorten the oldest tool results until the request fits again."""
        limit = int(self.window() * TRIM_AT)
        if await self.llm.count_tokens("chat", messages, tools) <= limit:
            return messages
        fitted = list(messages)
        for index, message in enumerate(fitted[:-2]):
            if message.get("role") == "tool" and len(str(message.get("content"))) > len(TRIMMED) * 2:
                fitted[index] = {**message, "content": str(message["content"])[:400] + "\n" + TRIMMED}
                if await self.llm.count_tokens("chat", fitted, tools) <= limit:
                    break
        return fitted

    # ---- compaction ---------------------------------------------------------
    async def compact(self, before: int | None = None, *, keep: int | None = None) -> bool:
        """Fold all but the newest ``keep`` raw messages into the summary. Returns False if nothing moved."""
        keep = self.config.keep_recent_messages if keep is None else keep
        rows = self._raw(before)
        fold = rows[: max(0, len(rows) - keep)]
        if not fold:
            return False
        previous = self.summary()
        lines = []
        for row in fold:
            stamp = row.message.at.astimezone(self.zone).strftime("%Y-%m-%d %H:%M")
            who = "Owner" if row.message.role == "user" else "Angela"
            lines.append(f"[{stamp}] {who}: {row.message.text}")
        words = max(300, min(1500, self.window() // 40))
        prompt = [
            {"role": "system", "content": SUMMARIZE.format(words=words)},
            {"role": "user", "content": ("EARLIER SUMMARY:\n" + (previous.text if previous else "(none)")
                                         + "\n\nNEW MESSAGES:\n" + "\n".join(lines))},
        ]
        try:
            completion = await self.llm.complete("fast", prompt, max_tokens=words * 3, temperature=0)
            text = completion.content.strip()
        except LLMError as exc:
            log.warning("could not summarize older conversation: %s", exc)
            text = ""
        if not text:
            # Still free the room; the raw messages remain searchable.
            text = (previous.text + "\n" if previous else "") + (
                f"(Messages until {lines[-1][1:17]} were left out; use search_history to look them up.)")
        self.db.execute("INSERT INTO summaries (upto_message_id, text, at) VALUES (?, ?, ?)",
                        (fold[-1].id, text, clock.iso(clock.utcnow())))
        log.info("compacted %d messages into the conversation summary", len(fold))
        return True
