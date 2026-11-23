"""Bind a delivered answer to the original authorized recall, in process only."""
from __future__ import annotations

from packages.protocol.contracts.memory import RetrievedMemory


def bind_delivered_answer(memory, identity, retrieved, final_text):
    captures = tuple(getattr(retrieved, "_answer_captures", ()))
    if not captures:
        return None
    # Only the opaque original capture objects grant access to record_answer.
    # Do not retain large model-visible traces, or reconstruct handles on restart.
    authority = RetrievedMemory("", _answer_captures=captures)

    async def record(confirmed_identity, confirmed_text):
        if confirmed_identity.key != identity.key or confirmed_text != final_text:
            raise PermissionError("Final answer or owner changed after recall")
        outcome = await memory.record_answer(identity, authority, final_text)
        results = outcome["domains"]
        if outcome["status"] != "recorded" or len(results) != len(captures):
            raise RuntimeError("Missing answer capture outcome")
        deferred = False
        for domain in results:
            result = domain["result"]
            if result.get("status") == "enqueue_failed":
                raise RuntimeError("Graph answer queue is temporarily unavailable")
            if any(isinstance(lane, dict) and lane.get("status") == "fanout_pending"
                   for lane in result.get("lanes", {}).values()):
                raise RuntimeError("Graph answer queue fanout is pending")
            deferred |= domain["background"]["status"].startswith("deferred")
        return "recorded_background_deferred" if deferred else "recorded"

    return record
