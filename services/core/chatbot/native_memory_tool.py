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


def _extract_temporal_and_associations(raw: dict | None) -> dict[str, object]:
    """Extract concise temporal bounds, revision indicators, and source associations from raw recall."""
    if not isinstance(raw, dict):
        return {}
    timestamps: list[str] = []
    event_dates: list[str] = []
    linked_sources: list[str] = []
    seen_links: set[str] = set()

    for group in ("events", "claims", "history", "clarifications", "memories"):
        for row in raw.get(group, ()) or ():
            if not isinstance(row, dict):
                continue
            for tkey in ("recorded_at", "created_at", "updated_at", "timestamp"):
                val = row.get(tkey)
                if isinstance(val, str) and val.strip():
                    timestamps.append(val.strip())
            event_on = row.get("event_on")
            if isinstance(event_on, str) and event_on.strip():
                event_dates.append(event_on.strip())
            for lkey in ("id", "source_id", "anchor_id", "clarification_of", "supersedes"):
                lval = row.get(lkey)
                if isinstance(lval, str) and lval and lval not in seen_links:
                    seen_links.add(lval)
                    linked_sources.append(lval)
            for s_id in row.get("support_ids", ()) or ():
                if isinstance(s_id, str) and s_id and s_id not in seen_links:
                    seen_links.add(s_id)
                    linked_sources.append(s_id)

    summary: dict[str, object] = {}
    if timestamps:
        ordered = sorted(set(timestamps))
        summary["earliest_recorded_at"] = ordered[0]
        summary["latest_recorded_at"] = ordered[-1]
    if event_dates:
        summary["event_dates"] = sorted(set(event_dates))[:12]
    if isinstance(raw.get("calendar_window"), dict):
        summary["calendar_window"] = dict(raw["calendar_window"])
    history_count = len(raw.get("history", ()) or ())
    clarification_count = len(raw.get("clarifications", ()) or ())
    if history_count or clarification_count:
        summary["revision_signals"] = {
            "history": history_count,
            "clarifications": clarification_count,
        }
    if linked_sources:
        summary["linked_sources"] = linked_sources[:24]
    return summary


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
    payload: dict[str, object] = {"status": "ok", "evidence": result.context}
    temporal_context = _extract_temporal_and_associations(result.raw_result)
    if temporal_context:
        payload["temporal_context"] = temporal_context
    return payload, result


def merge_observation(original, result):
    raw = dict(original.raw_result)
    for key in ("events", "claims", "history", "clarifications", "memories", "associations"):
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
