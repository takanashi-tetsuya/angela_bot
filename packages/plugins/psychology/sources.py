"""Bounded, attributable dialogue and recall evidence for one appraisal."""
from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from .contracts import Recall, Turn
from .plan import PlanPayload


class SocialPacketError(ValueError):
    """A local rejection with a fixed, non-content-bearing diagnostic code."""


def source_label(metadata: Any) -> dict[str, str | int]:
    """Project program-owned source identity; never serialize arbitrary metadata."""
    if not isinstance(metadata, dict):
        return {}
    label: dict[str, str | int] = {}
    for name in ("kind", "library_id"):
        value = metadata.get(name)
        if isinstance(value, str) and value:
            label[name] = value
    source = metadata.get("source")
    if not isinstance(source, dict):
        return label
    document_id = source.get("document_id")
    if isinstance(document_id, str) and document_id:
        label["document_id"] = document_id
    records = source.get("record_ids")
    if isinstance(records, list) and records:
        if isinstance(records[0], str) and records[0]:
            label["first_record_id"] = records[0]
        if isinstance(records[-1], str) and records[-1]:
            label["last_record_id"] = records[-1]
    count = source.get("record_count")
    if type(count) is int and count >= 0:
        label["record_count"] = count
    return label


def _recent_turns(messages: Sequence[Turn]) -> tuple[list[dict], int]:
    sources: list[dict] = []
    omitted = max(0, len(messages) - 12)
    remaining = 12_000
    # Keep a contiguous recent suffix. Never truncate a statement into a fact.
    recent = []
    for turn in reversed(messages[-12:]):
        content = str(turn.content)
        source_id = "turn:" + str(turn.message_id)
        original_user = getattr(turn, "source_user_text", None)
        parts = [{"id": source_id, "role": turn.role, "content": content}]
        if turn.role == "user" and original_user is not None and original_user != content:
            # Keep even an empty human input distinct from generated vision
            # observations. Never attribute an augmented caption to the player.
            generated = (content[len(original_user):].lstrip()
                         if original_user and content.startswith(original_user) else content)
            parts = [{"id": source_id, "role": "user", "content": original_user},
                     {"id": source_id + ":generated-context", "role": "model_generated_context",
                      "content": generated}]
        timestamp = getattr(turn, "history_timestamp", None)
        if isinstance(timestamp, str):
            for part in parts:
                part["recorded_at"] = timestamp
        size = sum(len(part["content"]) for part in parts)
        if size > remaining:
            omitted += len(messages[-12:]) - len(recent)
            break
        remaining -= size
        recent.append(parts)
    if not recent:
        raise SocialPacketError("current_turn_too_long" if messages else "missing_current_turn")
    for parts in reversed(recent):
        sources.extend(parts)
    return sources, omitted


def _recall_sources(memory: Recall) -> tuple[list[dict], int]:
    """Use rendered, audience-scoped graph evidence; keep private turn IDs when available."""
    sources: list[dict] = []
    omitted = 0
    graph_domains = memory.raw_result.get("domains")
    has_graph = isinstance(graph_domains, dict) and bool(graph_domains) and bool(memory.context)
    if has_graph:
        # The graph renderer retains scope, references, estimates and omission flags.
        # Full debug records can include material omitted by the authorized rendering.
        if len(memory.context) <= 8_000:
            return [{"id": "memory:retrieved-context", "role": "retrieved_context",
                     "content": memory.context}], 0
        omitted += 1

    memories = memory.raw_result.get("memories", [])
    knowledge = memory.raw_result.get("knowledge", [])
    remaining = 8_000
    if isinstance(memories, list) and memories:
        for index, row in enumerate(memories):
            if not isinstance(row, dict):
                continue
            content = str(row.get("memory", ""))
            if index >= 8 or not row.get("id") or len(content) > remaining:
                omitted += 1
                continue
            remaining -= len(content)
            sources.append({"id": "memory:" + str(row["id"]),
                            "role": "recalled_user_statement", "content": content})
    if isinstance(knowledge, list):
        for index, row in enumerate(knowledge):
            if not isinstance(row, dict):
                continue
            content = str(row.get("memory", ""))
            if index >= 8 or not row.get("id") or not content or len(content) > remaining:
                omitted += 1
                continue
            remaining -= len(content)
            sources.append({"id": "knowledge:" + str(row["id"]),
                            "role": "source_document", "content": content,
                            "source": source_label(row.get("metadata", {}))})
    if not has_graph and not memories and not knowledge and memory.context:
        if len(memory.context) <= remaining:
            sources.append({"id": "memory:retrieved-context", "role": "retrieved_context",
                            "content": memory.context})
        else:
            omitted += 1
    return sources, omitted


def build_packet(
    messages: Sequence[Turn],
    memory: Recall,
    persona: str = "",
    previous_role_state: dict | None = None,
) -> tuple[dict, dict[str, str], int]:
    """Assign packet-local references only to material visible on this turn."""
    sources, omitted_turns = _recent_turns(messages)
    recalled, omitted_recall = _recall_sources(memory)
    sources.extend(recalled)
    omitted = omitted_turns + omitted_recall
    original_refs = {s["id"] for s in sources}
    if len(original_refs) != len(sources):
        raise SocialPacketError("duplicate_source_identifier")
    source_map: dict[str, str] = {}
    counts = {"T": 0, "M": 0}
    for source in sources:
        prefix = "T" if source["id"].startswith("turn:") else "M"
        counts[prefix] += 1
        handle = f"{prefix}{counts[prefix]}"
        source_map[handle] = source["id"]
        source["id"] = handle
    schema = PlanPayload.model_json_schema()
    schema["properties"]["refs"]["items"] = {"type": "string", "enum": list(source_map)}
    schema["properties"]["refs"]["uniqueItems"] = True
    return ({"actor_context": persona, "previous_role_state": previous_role_state,
             "sources": sources,
             "omitted_sources": omitted, "output_schema": schema},
            source_map, omitted)
