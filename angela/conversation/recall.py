"""Looks things up in long-term memory before a turn, from the recent conversation.

The current message alone is often a poor query ("and what about the other one?").
The fast model reads the last few messages and writes up to three short searches;
their results are merged. When the fast model is unavailable, the current message
is the query. The model can still search on its own with ``recall_memory``.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from angela.llm import LLM, LLMError
from angela.memory import MemoryItem, MemoryService

log = logging.getLogger(__name__)

MAX_QUERIES = 3
SKIP_RECALL = re.compile(
    r"(?:不要|別|别|不用|請勿|请勿).{0,6}(?:記憶|记忆|歷史|历史)|"
    r"(?:記憶|履歴).{0,10}(?:ないで|せず)|(?:don't|do not|without) .{0,20}(?:memory|history|memories)", re.I)
RECALL_TOOLS = frozenset({"recall_memory", "search_history", "search_tool_results", "read_full"})

PLAN_SCHEMA = {
    "type": "object",
    "properties": {"queries": {"type": "array", "items": {"type": "string"}, "maxItems": MAX_QUERIES}},
    "required": ["queries"],
    "additionalProperties": False,
}

PLAN_PROMPT = """You prepare a memory lookup for Angela, a personal assistant, before she answers her owner.
Long-term memory holds short facts about the owner (people, plans, preferences, history), usually phrased like
"Owner's sister is called Mio" or "Owner is preparing for a job interview on 12-20".
Read the recent conversation and the owner's new message. Write up to {n} short search queries for facts that would
help answer well, resolving words like "it", "she" or "that place" from the conversation. Write each query in the
language the facts were most likely said in. Return {{"queries": []}} when no lookup is needed (greetings, thanks).
Answer with JSON only."""


async def plan_queries(llm: LLM, recent: list[dict[str, Any]], text: str) -> list[str]:
    lines = []
    for message in recent[-6:]:
        content = message.get("content")
        if isinstance(content, str) and message.get("role") in ("user", "assistant"):
            who = "Owner" if message["role"] == "user" else "Angela"
            lines.append(f"{who}: {content[:400]}")
    prompt = [
        {"role": "system", "content": PLAN_PROMPT.format(n=MAX_QUERIES)},
        {"role": "user", "content": "RECENT CONVERSATION:\n" + ("\n".join(lines) or "(none)")
                                    + f"\n\nNEW MESSAGE FROM THE OWNER:\n{text[:2000]}"},
    ]
    data = await llm.complete_json("fast", prompt, PLAN_SCHEMA, max_tokens=200)
    queries = data.get("queries")
    if not isinstance(queries, list):
        raise LLMError("no queries list")
    return [str(q).strip() for q in queries if str(q).strip()][:MAX_QUERIES]


async def recall(llm: LLM, memory: MemoryService, recent: list[dict[str, Any]], text: str, *,
                 limit: int, plan: bool) -> list[MemoryItem]:
    if not limit or not text.strip():
        return []
    queries = [text[:1000]]
    if plan:
        try:
            queries = await plan_queries(llm, recent, text)
        except (LLMError, ValueError) as exc:
            log.info("recall planning failed, searching with the message itself: %s", exc)
    if not queries:
        return []
    results = await asyncio.gather(*(memory.search(query, limit) for query in queries), return_exceptions=True)
    best: dict[str, MemoryItem] = {}
    for result in results:
        if isinstance(result, BaseException):
            log.warning("memory search failed: %s", result)
            continue
        for item in result:
            known = best.get(item.id)
            if known is None or (item.score or 0) > (known.score or 0):
                best[item.id] = item
    ranked = sorted(best.values(), key=lambda item: item.score if item.score is not None else 0, reverse=True)
    return ranked[:limit]
