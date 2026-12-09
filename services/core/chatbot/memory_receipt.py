"""Ephemeral, owner-scoped evidence receipts; retrieval is not model introspection."""
from __future__ import annotations

from dataclasses import dataclass
import json
import re

from packages.protocol.contracts.memory import uses_source_ledger

_INSPECTION = re.compile(
    r"記憶|记忆|記録|記憶の根拠|根拠|依據|依据|採信|採用|哪條|哪条|memory|memories|evidence|source",
    re.I,
)


@dataclass(frozen=True)
class MemoryReceipt:
    delivery_id: str
    recorded_at: str | None
    status: str
    records: tuple[dict, ...]
    prospective: bool
    native_calls: int = 0


def _key(host, identity, session):
    # The existing authenticated owner mapping is authoritative.
    return host.sessions.scope_key(session)


def _eligible(host, turn):
    request = turn.request
    return bool(request.character_life and request.character_life.allows(request.identity, request.session_key)
                and not request.public_group_context and uses_source_ledger(host.memory_system))


def remember_delivery(host, turn, reply):
    """Only a delivered result gets a receipt; no new durable conversation data."""
    if not _eligible(host, turn):
        return
    request = turn.request
    key = _key(host, request.identity, request.session_key)
    stage = reply.generation_metadata.get("producer_stage", "")
    raw = turn.memory.raw_result
    rows = []
    if (stage.startswith("writer_") and turn.memory.context and not turn.memory.error
            and request.web is None and not turn.plan.route.creative):
        for field in ("events", "claims", "history", "clarifications"):
            for item in raw.get(field, ()):
                source = item.get("id") if field == "events" else item.get("reply_id") if field == "clarifications" else item.get("source_id")
                if not source:
                    continue
                row = {"source_id": source, "kind": field}
                for name in ("recorded_at", "event_on", "known_from", "next_report_at", "effective_at_cutoff"):
                    if name in item:
                        row[name] = item[name]
                if field in {"claims", "history"}:
                    row["claim_kind"] = item.get("kind")
                if row not in rows:
                    rows.append(row)
    # Bound the latest receipt to a small number of source records. Never cache
    # original user text; resolve it from the authorized ledger when requested.
    if not hasattr(host, "_memory_receipts"):
        host._memory_receipts = {}
    host._memory_receipts[key] = MemoryReceipt(reply.delivery_id, turn.recorded_at,
        "unavailable" if turn.memory.error else "retrieved" if rows else "no source records",
        tuple(rows[:20]), bool(raw.get("prospective_recall")),
        reply.generation_metadata.get("native_memory_actions", 0))


def clear_receipt(host, identity, session):
    store = getattr(host, "_memory_receipts", None)
    if store is not None:
        store.pop(_key(host, identity, session), None)


def previous_receipt(host, identity, session, life):
    """Return only verified private evidence still present in the source ledger."""
    if not life or not life.allows(identity, session):
        return None
    receipt = getattr(host, "_memory_receipts", {}).get(_key(host, identity, session))
    if receipt is None:
        return None
    rows = []
    read = getattr(host.memory_system, "delivered_source_text", None)
    if read is None:
        return None
    try:
        texts = {source: read(identity, session, source) for source in {row["source_id"] for row in receipt.records}}
    except (OSError, ValueError, RuntimeError):
        return {"delivery_id": receipt.delivery_id, "recorded_at": receipt.recorded_at,
                "status": "source verification unavailable", "prospective": receipt.prospective,
                "records": [], "note": "Source verification failed; do not guess."}
    for row in receipt.records:
        text = texts[row["source_id"]]
        if text is not None:
            rows.append({**row, "source_excerpt": text[:180]})
    return {"delivery_id": receipt.delivery_id, "recorded_at": receipt.recorded_at,
            "status": receipt.status, "prospective": receipt.prospective, "native_calls": receipt.native_calls,
            "records": rows, "note": "Retrieved source records, not proof of causal model use. "
            "A ledger-effective revision is not proof of the LLM's decision. Missing or forgotten sources are omitted."}


def inspection_context(host, turn):
    if not _eligible(host, turn) or not _INSPECTION.search(turn.request.source_text):
        return ""
    receipt = previous_receipt(host, turn.request.identity, turn.request.session_key, turn.request.character_life)
    return json.dumps(receipt, ensure_ascii=False) if receipt else ""


def render_receipt(receipt):
    if receipt is None:
        return "直前の回答の記憶参照記録はないわ。"
    heading = "直前の回答に提供された記憶（実際に採用したと証明できるものではない）"
    lines = [heading, f"時刻：{receipt['recorded_at'] or '不明'}",
             f"状態：{receipt['status']}", f"追加検索：{'あり' if receipt['prospective'] else 'なし'}",
             f"記憶ツール呼び出し：{receipt.get('native_calls', 0)}"]
    for row in receipt["records"]:
        line = f"{row['source_id']} | {row.get('recorded_at', '時刻不明')} | {row['source_excerpt']}"
        if "effective_at_cutoff" in row:
            line += " [帳簿上有効]" if row["effective_at_cutoff"] else " [帳簿上非有効]"
        lines.append(line)
    if not receipt["records"]:
        lines.append("参照できる原文はないわ。")
    return "\n".join(lines)[:3500]
