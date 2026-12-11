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
from angela.llm import LLM, ContextTooLarge, LLMError
from angela.llm.tokens import estimate_messages, estimate_text

from .events import EventStore, pair_tool_calls, read_hint
from .history import History, Row

log = logging.getLogger(__name__)

# When a request would not fit, tool results are cut to their start and end...
RESULT_HEAD, RESULT_TAIL = 1200, 300
# ...and, as a last resort, so is the owner's current message.
# (characters kept at the start, at the end), tried in turn until the request fits.
MESSAGE_CUTS = ((2000, 1000), (800, 400), (300, 100))
# A single message is cut to this many characters when it is folded into the summary.
LINE_CHARS = 4000
CHUNK_MARGIN = 1.3
# Marks the message that starts the current turn (the owner's message or a background instruction).
# Keys starting with "_" never reach the server.
CURRENT = "_current"
LEFT_OUT = ("\n\n(Some earlier messages were left out of this request to fit the context window. "
            "Find them with search_history or search_tool_results.)")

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
                    tools: list[dict[str, Any]], *, before: int | None = None,
                    owner_message_id: int | None = None) -> list[dict[str, Any]]:
        """System prompt, conversation and current messages: compacted when past ``compact_at`` of the window,
        then held to the hard limit by ``fit``."""
        limit = min(int(self.window() * self.config.compact_at), self.budget())
        for attempt in range(3):
            summary, conversation = self.conversation(before)
            messages = [{"role": "system", "content": system(summary)}, *conversation, *current]
            if await self.llm.count_tokens("chat", messages, tools) <= limit:
                break
            if attempt == 2 or not await self.compact(
                    before, keep=self.config.keep_recent_messages if attempt == 0 else 2):
                break
        return await self.fit(messages, tools, owner_message_id=owner_message_id)

    def budget(self) -> int:
        return self.llm.input_budget("chat")

    async def _fits(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> bool:
        return await self.llm.count_tokens("chat", messages, tools) <= self.budget()

    async def fit(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], *,
                  owner_message_id: int | None = None) -> list[dict[str, Any]]:
        """The hard limit, checked before every request: make it fit the window minus the reply's room, or refuse.

        In order: cut tool results to their start and end (newest included), leave out the oldest
        exchanges whole (a tool call always goes with its result), then cut the owner's current
        message. The system prompt, the tools and the newest step are never removed; if they alone
        do not fit, ContextTooLarge is raised and nothing is sent.
        """
        messages = pair_tool_calls(messages)
        if await self._fits(messages, tools):
            return messages
        messages = [self._cut_result(m) if m.get("role") == "tool" else m for m in messages]
        if await self._fits(messages, tools):
            return messages
        messages = await self._leave_out_oldest(messages, tools)
        if await self._fits(messages, tools):
            return messages
        whole = messages
        for head, tail in MESSAGE_CUTS:
            messages = [self._cut_owner_message(m, owner_message_id, head, tail) if m.get(CURRENT) else m
                        for m in whole]
            if await self._fits(messages, tools):
                return messages
        size = await self.llm.count_tokens("chat", messages, tools)
        raise ContextTooLarge(f"the system prompt, tools and newest step alone need about {size} tokens; "
                              f"only {self.budget()} fit")

    def _cut_result(self, message: dict[str, Any]) -> dict[str, Any]:
        content = str(message.get("content") or "")
        if len(content) <= RESULT_HEAD + RESULT_TAIL + 200:
            return message
        hint = read_hint(self.events.result_id(str(message.get("tool_call_id"))))
        cut = len(content) - RESULT_HEAD - RESULT_TAIL
        return {**message, "content": (f"{content[:RESULT_HEAD]}\n[... {cut} characters cut to fit the context "
                                       f"window{hint}]\n{content[-RESULT_TAIL:]}")}

    def _cut_owner_message(self, message: dict[str, Any], message_id: int | None,
                           head: int, tail: int) -> dict[str, Any]:
        content = message.get("content")
        if not isinstance(content, str) or len(content) <= head + tail + 100:
            return message
        where = (f"read it with read_full(source='message', id={message_id})" if message_id
                 else "it is saved in the conversation history")
        cut = len(content) - head - tail
        return {**message, "content": (f"{content[:head]}\n[... {cut} characters of the owner's message were cut to fit the context "
                                       f"window; the full text is saved, {where}]\n{content[-tail:]}")}

    async def _leave_out_oldest(self, messages: list[dict[str, Any]],
                                tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Drop whole exchanges, oldest first, keeping the system prompt, the owner's current message and the
        newest step. An exchange is a user message, or an assistant message with the results of its calls."""
        system, rest = messages[0], messages[1:]
        units: list[list[dict[str, Any]]] = []
        for message in rest:
            if message.get("role") == "tool" and units:
                units[-1].append(message)
            else:
                units.append([message])
        starts = [i for i, unit in enumerate(units) if unit[0].get(CURRENT)]
        steps = [i for i, unit in enumerate(units) if unit[0].get("role") == "assistant" and len(unit) > 1]
        protected = {len(units) - 1, *starts[-1:], *(i for i in steps[-1:] if not starts or i > starts[-1])}
        removable = [i for i in range(len(units)) if i not in protected]
        dropped: set[int] = set()
        step = max(1, len(removable) // 8)
        while removable:
            dropped.update(removable[:step])
            removable = removable[step:]
            kept = [m for i, unit in enumerate(units) if i not in dropped for m in unit]
            candidate = [{**system, "content": str(system.get("content") or "") + LEFT_OUT}, *kept]
            if await self._fits(candidate, tools):
                return candidate
        kept = [m for i, unit in enumerate(units) if i not in dropped for m in unit]
        return [{**system, "content": str(system.get("content") or "") + (LEFT_OUT if dropped else "")}, *kept]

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
            text = row.message.text
            if len(text) > LINE_CHARS:  # one huge paste must not block the summary; it stays searchable
                text = text[:LINE_CHARS] + f" [... {len(text) - LINE_CHARS} more characters]"
            lines.append(f"[{stamp}] {who}: {text}")
        words = max(300, min(1500, self.window() // 40))
        text = previous.text if previous else ""
        summarized = True
        for chunk in self._chunks(lines, text, words):
            merged = await self._summarize(text, chunk, words)
            summarized = summarized and bool(merged)
            text = merged or text
        if not summarized:
            # Still free the room; the raw messages remain searchable.
            text = (text + "\n" if text else "") + (
                f"(Messages until {lines[-1][1:17]} were left out; use search_history to look them up.)")
        self.db.execute("INSERT INTO summaries (upto_message_id, text, at) VALUES (?, ?, ?)",
                        (fold[-1].id, text, clock.iso(clock.utcnow())))
        log.info("compacted %d messages into the conversation summary", len(fold))
        return True

    def _summary_prompt(self, previous: str, lines: list[str], words: int) -> list[dict[str, Any]]:
        return [
            {"role": "system", "content": SUMMARIZE.format(words=words)},
            {"role": "user", "content": ("EARLIER SUMMARY:\n" + (previous or "(none)")
                                         + "\n\nNEW MESSAGES:\n" + "\n".join(lines))},
        ]

    def _chunks(self, lines: list[str], previous: str, words: int) -> list[list[str]]:
        """Split the messages to fold so each summary request fits the fast model's window.

        Sized with the local estimate and a wide margin (the final check in the client still applies),
        so a long fold does not cost one tokenizer call per line."""
        budget = (self.llm.input_budget("fast", words * 3) - words * 2) / CHUNK_MARGIN
        used = estimate_messages(self._summary_prompt(previous, [], words))
        chunks: list[list[str]] = [[]]
        for line in lines:
            cost = estimate_text(line) + 1
            if chunks[-1] and used + cost > budget:
                chunks.append([])
                used = estimate_messages(self._summary_prompt(previous, [], words)) + words * 2
            chunks[-1].append(line)
            used += cost
        return chunks

    async def _summarize(self, previous: str, lines: list[str], words: int) -> str:
        try:
            completion = await self.llm.complete("fast", self._summary_prompt(previous, lines, words),
                                                 max_tokens=words * 3, temperature=0)
            return completion.content.strip()
        except LLMError as exc:
            log.warning("could not summarize older conversation: %s", exc)
            return ""

