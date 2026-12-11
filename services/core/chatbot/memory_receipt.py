"""Ephemeral, owner-scoped evidence receipts; retrieval is not model introspection."""
from __future__ import annotations

from dataclasses import dataclass
import json
import re

from packages.protocol.contracts.memory import uses_source_ledger
from services.core.personal_dialogue_turn import DialogueRead

_INSPECTION = re.compile(
    r"記憶|记忆|記録|記憶の根拠|根拠|依據|依据|採信|採用|哪條|哪条|工具|ツール|tool|memory|memories|evidence|source",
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
    tool_observations: tuple[tuple[str, str], ...] = ()


def _eligible(host, turn):
    request = turn.request
    return bool(request.character_life and request.character_life.allows(request.identity, request.session_key)
                and not request.public_group_context and uses_source_ledger(host.memory_system))


@dataclass(frozen=True)
class PendingMemoryReceipt:
    """A RAM-only candidate bound to the generation's authorized history revision."""
    state: object
    revision: int
    receipt: MemoryReceipt

    def acknowledge(self, host, identity, session, delivery_id):
        state = host.sessions.derived_context(identity, session)
        if (state is self.state and state.revision == self.revision
                and self.receipt.delivery_id == delivery_id):
            state.receipt = self.receipt


def receipt_context(host, request):
    if (not request.character_life or not request.character_life.allows(request.identity, request.session_key)
            or request.public_group_context or not uses_source_ledger(host.memory_system)):
        return None
    state = host.sessions.derived_context(request.identity, request.session_key)
    return (state, state.revision) if state is not None else None


def prepare_receipt(host, turn, reply, context):
    """Capture reference metadata, without recording an undelivered response."""
    if context is None or not _eligible(host, turn):
        return None
    state, revision = context
    if state.revision != revision:
        return None
    request = turn.request
    if host.sessions.derived_context(request.identity, request.session_key) is not state:
        return None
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
    observations = tuple(
        (row["name"], row["status"])
        for row in reply.generation_metadata.get("native_tool_observations", ())
        if isinstance(row, dict)
        and row.get("name") in (DialogueRead.PUBLIC_NAME.value, DialogueRead.MEMORY.value,
                               DialogueRead.WEB_PAGE.value, DialogueRead.KNOWLEDGE.value)
        and row.get("status") in ("ok", "empty", "unavailable", "denied")
    )[:2]
    receipt = MemoryReceipt(reply.delivery_id, turn.recorded_at,
        "unavailable" if turn.memory.error else "retrieved" if rows else "no source records",
        tuple(rows[:20]), bool(raw.get("prospective_recall")),
        reply.generation_metadata.get("native_memory_actions", 0), observations)
    return PendingMemoryReceipt(state, revision, receipt)


def remember_delivery(host, turn, reply):
    context = receipt_context(host, turn.request)
    pending = prepare_receipt(host, turn, reply, context)
    if pending is not None:
        pending.acknowledge(host, turn.request.identity, turn.request.session_key, reply.delivery_id)


def clear_receipt(host, identity, session):
    state = host.sessions.derived_context(identity, session)
    if state is not None:
        state.receipt = None


def previous_receipt(host, identity, session, life):
    """Return only verified private evidence still present in the source ledger."""
    if not life or not life.allows(identity, session):
        return None
    state = host.sessions.derived_context(identity, session)
    receipt = state.receipt if state is not None else None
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
                "records": [], "tool_observations": [
                    {"name": name, "status": status} for name, status in receipt.tool_observations],
                "note": "Source verification failed; do not guess."}
    for row in receipt.records:
        text = texts[row["source_id"]]
        if text is not None:
            rows.append({**row, "source_excerpt": text[:180]})
    return {"delivery_id": receipt.delivery_id, "recorded_at": receipt.recorded_at,
            "status": receipt.status, "prospective": receipt.prospective, "native_calls": receipt.native_calls,
            "records": rows, "tool_observations": [
                {"name": name, "status": status} for name, status in receipt.tool_observations],
            "note": "Retrieved source records, not proof of causal model use. Tool observations record outcomes, not proof of external claims. "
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
    for observation in receipt.get("tool_observations", ()):
        lines.append(f"Tool: {observation['name']} · {observation['status']}")
    for row in receipt["records"]:
        line = f"{row['source_id']} | {row.get('recorded_at', '時刻不明')} | {row['source_excerpt']}"
        if "effective_at_cutoff" in row:
            line += " [帳簿上有効]" if row["effective_at_cutoff"] else " [帳簿上非有効]"
        lines.append(line)
    if not receipt["records"]:
        lines.append("参照できる原文はないわ。")
    return "\n".join(lines)[:3500]
