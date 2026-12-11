"""What the model sees of the conversation, sized in tokens against the real context window.

The prompt is the fixed system message, the summary of older conversation, the raw
messages since that summary, and the current turn with its live data. Recent turns also show their tool
calls and results again. When the prompt passes ``compact_at`` of the window, older
messages are folded into a new summary, which is stored; the raw messages stay in
the database and the model can still find them with ``search_history``.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from angela.config import ConversationConfig
from angela.infra import clock
from angela.infra.db import Database
from angela.llm import LLM, ContextTooLarge, LLMError
from angela.llm.tokens import estimate_messages, estimate_text

from .events import RESULT_ID, EventStore, pair_tool_calls, read_hint
from .history import History, Row
from .prompt import REQUEST_CHARS, history_message

log = logging.getLogger(__name__)

# When a request would not fit, tool results are cut to their start and end...
RESULT_HEAD, RESULT_TAIL = 1200, 300
# ...and, as a last resort, so is the owner's current message.
# (characters kept at the start, at the end), tried in turn until the request fits.
MESSAGE_CUTS = ((2000, 1000), (800, 400), (300, 100))
# A single message is cut to this many characters when it is folded into the summary.
LINE_CHARS = 4000
CHUNK_MARGIN = 1.3
BACKGROUND_HISTORY = 20
# The assistant's running summary is part of history, after the template's system and tools.
SUMMARY = "_summary"
LEFT_OUT = ("(Some earlier messages were left out of this request to fit the context window. "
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

    def _raw(self, before: int | None, summary: Summary | None) -> list[Row]:
        return self.history.rows(summary.upto if summary else self.history.floor(), before)

    def conversation(self, system: str, before: int | None = None, *, background: bool = False) -> list[dict[str, Any]]:
        """Keep the system and summary first. Only replay messages newer than the summary."""
        messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
        summary = self.summary()
        if summary:
            label = "EARLIER CONVERSATION (summary, use search_history for originals)\n"
            messages.append({"role": "assistant", "content": label + summary.text, SUMMARY: True})
        if background:
            recent = self.history.recent(BACKGROUND_HISTORY, after=summary.upto if summary else 0)
            messages.extend(history_message(item, self.zone) for item in recent)
            return messages

        rows = self._raw(before, summary)
        newest_turns = [row.turn_id for row in reversed(rows) if row.message.role == "assistant" and row.turn_id]
        keep = set(list(dict.fromkeys(newest_turns))[: self.config.tool_trace_turns])
        for row in rows:
            item = row.message
            if item.role == "assistant" and row.turn_id in keep:
                messages.extend(self.events.trace(row.turn_id))
                keep.discard(row.turn_id)
            messages.append(history_message(item, self.zone))
        return messages

    # ---- sizing -----------------------------------------------------------
    def window(self) -> int:
        return self.llm.context_window("chat")

    async def build(self, system: str, current: dict[str, Any],
                    tools: list[dict[str, Any]], *, before: int | None = None,
                    owner_message_id: int | None = None) -> list[dict[str, Any]]:
        """System prompt, conversation and current messages: compacted when past ``compact_at`` of the window,
        then held to the hard limit by ``fit``."""
        limit = min(int(self.window() * self.config.compact_at), self.budget())
        for attempt in range(3):
            messages = [*self.conversation(system, before), current]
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
            messages = [self._cut_owner_message(m, owner_message_id, head, tail) if REQUEST_CHARS in m else m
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
        hint = read_hint(message.get(RESULT_ID))
        cut = len(content) - RESULT_HEAD - RESULT_TAIL
        return {**message, "content": (f"{content[:RESULT_HEAD]}\n[... {cut} characters cut to fit the context "
                                       f"window{hint}]\n{content[-RESULT_TAIL:]}")}

    def _cut_owner_message(self, message: dict[str, Any], message_id: int | None,
                           head: int, tail: int) -> dict[str, Any]:
        length = message[REQUEST_CHARS]
        if length <= head + tail + 100:
            return message
        content = message["content"]
        full = content[0]["text"] if isinstance(content, list) else content
        text = full[-length:]
        where = (f"read it with read_full(source='message', id={message_id})" if message_id
                 else "it is saved in the conversation history")
        cut = length - head - tail
        shortened = (f"{text[:head]}\n[... {cut} characters of the request were cut to fit the context "
                     f"window; the full text is saved, {where}]\n{text[-tail:]}")
        full = full[:-length] + shortened
        updated = [{**content[0], "text": full}, *content[1:]] if isinstance(content, list) else full
        return {**message, "content": updated, REQUEST_CHARS: len(shortened)}

    async def _leave_out_oldest(self, messages: list[dict[str, Any]],
                                tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Drop whole exchanges, oldest first, keeping the system prompt, the owner's current message and the
        newest step. An exchange is a user message, or an assistant message with the results of its calls."""
        has_summary = len(messages) > 1 and messages[1].get(SUMMARY)
        rest = messages[2:] if has_summary else messages[1:]
        units: list[list[dict[str, Any]]] = []
        for message in rest:
            if message.get("role") == "tool" and units:
                units[-1].append(message)
            else:
                units.append([message])
        starts = [i for i, unit in enumerate(units) if REQUEST_CHARS in unit[0]]
        steps = [i for i, unit in enumerate(units) if unit[0].get("role") == "assistant" and len(unit) > 1]
        protected = {len(units) - 1, *starts[-1:], *(i for i in steps[-1:] if not starts or i > starts[-1])}
        removable = [i for i in range(len(units)) if i not in protected]
        if not removable:
            return messages

        # Never edit the system prompt to signal a shortened history.
        note = messages[1]["content"] if has_summary else ""
        if not note.endswith(LEFT_OUT):
            note = (note + "\n\n" if note else "") + LEFT_OUT
        prefix = [messages[0], {"role": "assistant", "content": note, SUMMARY: True}]
        candidate = messages
        step = max(1, len(removable) // 8)
        for start in range(0, len(removable), step):
            for i in removable[start:start + step]:
                units[i] = []
            candidate = [*prefix, *(m for unit in units for m in unit)]
            if await self._fits(candidate, tools):
                break
        return candidate

    # ---- compaction ---------------------------------------------------------
    async def compact(self, before: int | None = None, *, keep: int | None = None) -> bool:
        """Fold all but the newest ``keep`` raw messages into the summary. Returns False if nothing moved."""
        keep = self.config.keep_recent_messages if keep is None else keep
        previous = self.summary()
        rows = self._raw(before, previous)
        fold = rows[: max(0, len(rows) - keep)]
        if not fold:
            return False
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

