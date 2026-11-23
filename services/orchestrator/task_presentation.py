"""Bounded plain-text completion messages derived from verified, owner-scoped observations."""


def _plain(value, limit):
    if not isinstance(value, str) or not value:
        return ""
    # Suppress control sequences and directional overrides from external documents.
    text = " ".join("".join(ch if ch.isprintable() else " " for ch in value).split())
    return text if len(text) <= limit else text[:max(0, limit - 1)] + "…"


def completion_message(steps, recurring):
    heading = "本輪檢查已完成。" if recurring else "任務已完成驗證。"
    allowance = (700 - len(heading) - len(steps)) // len(steps)
    summaries = []
    for step in steps:
        note = step["result"]
        source = _plain(note.get("source"), max(8, min(100, allowance // 3)))
        summary = _plain(note.get("summary"), max(8, min(200, allowance // 3)))
        delta = note.get("difference") or {}
        evidence = []
        for key, label in (("added", "新增"), ("removed", "移除")):
            lines = delta.get(key) if isinstance(delta, dict) else None
            if isinstance(lines, list) and lines:
                evidence.append(label + "「" + _plain(lines[0], max(12, allowance // 4)) + "」")
        if not evidence and isinstance(note.get("excerpts"), list) and note["excerpts"]:
            evidence.append("摘錄「" + _plain(note["excerpts"][0], max(12, allowance // 2)) + "」")
        suggestion = _plain(note.get("suggestion"), min(100, allowance // 3))
        parts = ([source] if source else []) + ([summary] if summary else []) + evidence
        if suggestion:
            parts.append("建議：" + suggestion)
        if parts:
            summaries.append(_plain(" ".join(parts), allowance))
    return heading + "\n".join(summaries)
