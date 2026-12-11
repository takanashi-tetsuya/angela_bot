"""Read-only model-initiated search of the verified owner's local source ledger."""
from __future__ import annotations

import asyncio
import json
import os
import re

from packages.protocol.contracts.memory import MemoryRoute, RetrievedMemory
from services.core.personal_dialogue_turn import DialogueRead
from .reply import require_live_task
from .tool_description import ToolDefinition, ToolDescription

MEMORY_RECALL_TOOL = ToolDefinition(
    name=DialogueRead.MEMORY.value,
    description=ToolDescription(
        purpose="Search authorized personal conversation records for past facts, events, preferences and corrections.",
        use_when="A relevant fact is missing or uncertain; before asking a personal question, search for any earlier answer when it is absent from supplied evidence.",
        observation="ok: compact evidence with original wording, dates, source references and omitted record counts; empty: no relevant evidence; unavailable or denied: lookup did not succeed.",
        limits="Read-only; does not create or edit records or notes. Choose a query and optionally refine it once. Respect an explicit request not to recall memory.",
    ),
    properties={
        "query": {"type": "string", "minLength": 1, "maxLength": 400,
                  "description": "One focused natural-language query concerning the missing personal information."},
    },
    prompt_guidance=(
        "To find an archived agent action, reflection or task outcome, query by ID or a distinctive keyword. "
        "Omitted records may still contain relevant evidence; use the remaining recall allowance to refine the query if needed."
    ),
)

_NO_MEMORY = re.compile(r"(?:不要|別|别|不用|不必)(?:再)?(?:查|搜尋|搜索|讀取|查看|調取|使用|回憶)(?:我的|過去的)?(?:記憶|记忆|回憶|回忆|聊天記錄)|"
                        r"記憶(?:を)?(?:検索|参照)しないで|(?:do not|don't) (?:search|recall|use) (?:my |your )?memor", re.I)


def eligible(host, turn, writer):
    from .public_search_agent import native_supported

    r = turn.request
    return bool(os.getenv("ANGELA_NATIVE_MEMORY_TOOL", "1").strip().casefold() not in {"0","off","false","no"}
                and getattr(host.memory_system, "backend_name", "") == "mem0"
                and r.character_life and r.character_life.allows(r.identity, r.session_key)
                and not r.public_group_context and not r.voice_turn and r.web is None
                and writer.mentioned is None and not turn.plan.route.creative
                and r.source_text == r.text and r.allowed_scopes is None
                and not _NO_MEMORY.search(r.source_text)
                and native_supported(writer.engine) and native_supported(getattr(host, "chat_engine", None)))


# Keep source IDs beside their evidence, rather than repeating every ID in
# a separate linked_sources array. The complete raw result remains in Core.
_MEMORY_FIELDS = {
    "events": ("id", "speaker", "recorded_at", "event_on", "original", "text",
               "calendar_evidence", "supersedes"),
    "claims": ("kind", "key", "value", "quote", "source_id", "recorded_at",
               "due_at", "deliver_at", "support_ids"),
    "history": ("id", "kind", "key", "value", "quote", "source_id", "recorded_at",
                "known_from", "next_report_at", "effective_at_cutoff", "support_ids"),
    "clarifications": ("id", "anchor_id", "reply_id", "clarification_of", "speaker",
                       "recorded_at", "original"),
    "associations": ("from", "to", "kind", "source_id", "support_ids"),
}
_MAX_EVIDENCE_BYTES = 6000
_MEMORY_REFERENCE = "Personal memory evidence (reference data):\n"


def compact_recall_context(result: RetrievedMemory) -> str:
    """Bound only the model-facing evidence; preserve the original retrieval for auditing."""
    raw = result.raw_result
    if not isinstance(raw, dict) or not any(raw.get(k) for k in _MEMORY_FIELDS):
        return result.context
    packed = {}
    for key in ("current_address", "history_as_of", "calendar_window", "temporal_reference"):
        if key in raw and raw[key] is not None:
            value = raw[key]
            if key == "temporal_reference" and isinstance(value, dict):
                value = {k: value[k] for k in ("as_of", "timezone") if k in value}
            packed[key] = value
    groups = {}
    for key, fields in _MEMORY_FIELDS.items():
        rows = []
        for row in raw.get(key, ()) or ():
            if not isinstance(row, dict):
                continue
            item = {k: row[k] for k in fields if k in row and row[k] is not None}
            if item.get("known_from") == item.get("recorded_at"):
                item.pop("known_from", None)
            # An identical quote is redundant only when the associated event
            # is actually included. Keep uncertain/changed wording verbatim.
            if item:
                rows.append(item)
        if rows:
            groups[key] = rows
    def encode(data):
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    def within(data):
        return len((_MEMORY_REFERENCE + encode(data)).encode("utf-8")) <= _MAX_EVIDENCE_BYTES - 180

    # Interleave the evidence types so a broad event list cannot crowd out
    # the first current claim or correction. Never silently trim text fields.
    omitted = {}
    for i in range(max(map(len, groups.values()), default=0)):
        for key, rows in groups.items():
            if i >= len(rows):
                continue
            row = dict(rows[i])
            if "quote" in row:
                existing = next((r for r in packed.get("events", ())
                                 if r.get("id") == row.get("source_id")), None)
                if existing and row["quote"] == existing.get("original", existing.get("text")):
                    row.pop("quote")
            before = packed.get(key, [])
            candidate = {**packed, key: [*before, row]}
            if within(candidate):
                packed = candidate
            else:
                omitted[key] = omitted.get(key, 0) + 1
    if omitted:
        packed["omitted"] = omitted
    return _MEMORY_REFERENCE + encode(packed)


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
    compact = compact_recall_context(result)
    if len(compact.encode("utf-8")) > _MAX_EVIDENCE_BYTES:
        return {"status": "unavailable", "reason": "Recall exceeded the context budget; refine the query."}, None
    return {"status": "ok", "evidence": compact}, result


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
