"""Read-only model-initiated search of the verified owner's local source ledger."""
from __future__ import annotations

import asyncio
import os
import re

from packages.protocol.contracts.memory import MemoryRoute, RetrievedMemory
from .public_search_agent import native_supported
from .reply import require_live_task

_NO_MEMORY = re.compile(r"(?:不要|別|别|不用|不必)(?:再)?(?:查|搜尋|搜索|讀取|查看|調取|使用|回憶)(?:我的|過去的)?(?:記憶|记忆|回憶|回忆|聊天記錄)|"
                        r"記憶(?:を)?(?:検索|参照)しないで|(?:do not|don't) (?:search|recall|use) (?:my |your )?memor", re.I)


def eligible(host, turn, writer):
    r = turn.request
    return bool(os.getenv("ANGELA_NATIVE_MEMORY_TOOL", "1").strip().casefold() not in {"0","off","false","no"}
                and getattr(host.memory_system, "backend_name", "") == "mem0"
                and r.character_life and r.character_life.allows(r.identity, r.session_key)
                and not r.public_group_context and not r.voice_turn and r.web is None
                and writer.mentioned is None and not turn.plan.route.creative
                and r.source_text == r.text and r.allowed_scopes is None
                and not _NO_MEMORY.search(r.source_text)
                and native_supported(writer.engine) and native_supported(getattr(host, "chat_engine", None)))


async def recall_personal(host, turn, query):
    """The model determines text only, never identity, scope, path, or operations."""
    r = turn.request
    try:
        result = await asyncio.wait_for(host.memory_system.recall(
            r.identity, query,
            route=MemoryRoute(True, False, False, "native_memory_tool", intensity="light",
                              knowledge_write_policy="none"),
            session_id=r.session_key, original_question=query, allowed_scopes=r.allowed_scopes,
            knowledge_bases=()), timeout=4)
        require_live_task()
    except (OSError, TimeoutError, ValueError, RuntimeError):
        return {"status": "unavailable"}, None
    if result.error:
        return {"status": "unavailable"}, None
    if not result.context:
        return {"status": "empty"}, None
    if len(result.context) > 16000:
        return {"status": "unavailable", "reason": "Recall exceeded the context budget; refine the query."}, None
    return {"status": "ok", "evidence": result.context}, result


def merge_observation(original, result):
    raw = dict(original.raw_result)
    for key in ("events", "claims", "history", "clarifications", "memories"):
        rows = list(raw.get(key, ()))
        def canonical(row):
            return {k: v for k,v in row.items() if k not in {"previous_recalled_at", "recalled_at"}}
        for row in result.raw_result.get(key, ()):
            if canonical(row) not in [canonical(r) for r in rows]:
                rows.append(row)
        if rows:
            raw[key] = rows
    raw["native_memory_recall"] = True
    return RetrievedMemory("\n\n".join(filter(None, (original.context,result.context))), raw,
                           domains=tuple(dict.fromkeys((*original.domains,*result.domains))),
                           _answer_captures=original._answer_captures)
