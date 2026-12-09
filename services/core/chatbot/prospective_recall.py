"""Bounded, private, response-driven recall for ordinary personal dialogue."""
from __future__ import annotations

import asyncio
import os
import re
from time import perf_counter

from packages.protocol.contracts.memory import MemoryRoute, RetrievedMemory
from services.core.chatbot.public_search_agent import native_supported
from services.core.chatbot.reply import require_live_task

# A draft follow-up question is a concrete prospective information need.
# Do not send the draft to a network search or treat it as a user statement.
def question_probe(draft: str) -> str:
    questions = re.findall(r"[^。！？!?\n]+[?？]", draft)
    return " ".join(questions[-1].split())[:240] if questions else ""


async def recall_for_draft(host, turn, writer, draft):
    from services.core.chatbot.native_memory_tool import _NO_MEMORY
    request = turn.request
    if (_NO_MEMORY.search(request.source_text) or os.getenv("ANGELA_PROSPECTIVE_RECALL", "1").strip().casefold() in {"0", "false", "no", "off"}
            or request.voice_turn or request.public_group_context or request.web is not None
            or writer.mentioned is not None or turn.plan.route.creative
            or not request.character_life or not request.character_life.allows(request.identity, request.session_key)
            or request.allowed_scopes is not None
            or request.source_text != request.text
            or not native_supported(writer.engine)
            or getattr(host.memory_system, "backend_name", "") != "mem0"
            or turn.memory.error):
        return None
    probe = question_probe(str(draft))
    if not probe or getattr(draft, "finish_reason", "") != "stop":
        return None
    # The user's original wording can help lexical retrieval across languages.
    # Never put the prospective query into the durable conversation or source ledger.
    query = request.source_text[:240] + "\n" + probe
    started = perf_counter()
    try:
        result = await asyncio.wait_for(host.memory_system.recall(
            request.identity, query,
            route=MemoryRoute(True, False, False, "prospective_reply", intensity="light",
                              knowledge_write_policy="none"),
            session_id=request.session_key, original_question=query,
            allowed_scopes=request.allowed_scopes, knowledge_bases=(),
        ), timeout=4)
        require_live_task()
    except (TimeoutError, OSError, ValueError, RuntimeError):
        return None
    finally:
        turn.timings["prospective_recall_seconds"] = round(perf_counter() - started, 6)
    # Only source-backed observations new to the current context justify a rewrite.
    # Empty or duplicate-only recall leaves the original reply intact.
    if result.error or not result.context or len(result.context) > 16000:
        return None
    old = turn.memory.raw_result
    new = result.raw_result
    keys = ("events", "claims", "clarifications", "history")
    def evidence_item(item):
        return {key: value for key, value in item.items()
                if key not in {"previous_recalled_at", "recalled_at"}}
    if not any(evidence_item(item) not in [evidence_item(row) for row in (old.get(key) or [])]
               for key in keys for item in (new.get(key) or [])):
        return None
    merged = dict(old)
    for key in keys + ("memories",):
        rows = list(old.get(key) or [])
        rows.extend(item for item in (new.get(key) or [])
                    if evidence_item(item) not in [evidence_item(row) for row in rows])
        if rows:
            merged[key] = rows
    merged["prospective_recall"] = True
    return RetrievedMemory(
        context="\n\n".join(filter(None, (turn.memory.context, result.context))),
        raw_result=merged, domains=tuple(dict.fromkeys((*turn.memory.domains, *result.domains))),
        _answer_captures=turn.memory._answer_captures,
    ), result.context
