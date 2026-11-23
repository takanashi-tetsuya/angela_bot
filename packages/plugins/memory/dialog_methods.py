"""Resolve first-person method questions to active passages from actual deliveries."""
from datetime import datetime
import json

from packages.plugins.memory.src.sennmem.implicit_preference import implicit_supports_query

from packages.protocol.contracts.memory import RetrievedMemory


def recall_methods(store, query, *, speaker, until, zone, raw, source_ids):
    seen = set()
    with store.method_reports(speaker, until) as reports:
        for row, proof in reports:
            if row["source_id"] not in source_ids or not implicit_supports_query(query, proof):
                continue
            source = row["text"]
            quote = proof.quote
            start, end = proof.start, proof.end
            if source.strip(" .?!。！？\n\t") == quote.strip(" .?!。！？\n\t"):
                quote, start, end = source, 0, len(source)
            locator = (row["source_id"], start, end)
            if locator in seen:
                continue
            event = {"id": row["source_id"], "speaker": row["speaker"], "original": quote,
                     "recorded_at": datetime.fromisoformat(row["recorded_at"]).astimezone(zone).isoformat(),
                     "method_evidence": {"basis": proof.basis, "setting": proof.setting,
                                         "purpose": proof.purpose, "source_span": [start, end]}}
            if len(json.dumps(raw["events"] + [event], ensure_ascii=False)) > 8000:
                continue
            raw["events"].append(event)
            seen.add(locator)
            raw["memories"].append({"id": row["source_id"], "memory": quote})
            if len(raw["events"]) == 8:
                break
    if not raw["events"]:
        return RetrievedMemory("", raw)
    prompt = ("【本對話受眾的記憶】events 保留本人交代習慣、用途或情境的原句。"
              "保留對方說的條件與做法，只有原句明說目的、偏好程度或實際效果，才這樣表述。\n"
              + json.dumps({"events": raw["events"]}, ensure_ascii=False))
    return RetrievedMemory(prompt, raw, domains=("private",))
