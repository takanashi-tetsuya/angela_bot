"""Describe a bounded observation. The durable note store compares source revisions."""
import json


def analyze(context, text: str) -> dict:
    if context.tool == "fetch_issue":
        try:
            issue = json.loads(text)
        except ValueError:
            issue = None
        if isinstance(issue, dict):
            fields = {key: str(issue[key])[:180] for key in ("title", "state", "updated_at")
                      if key in issue and isinstance(issue[key], str)}
            if fields:
                return {"summary": f"議題狀態為 {fields.get('state', '?')}，最近更新於 {fields.get('updated_at', '?')}。",
                        "excerpts": [f"{key} = {value}" for key, value in fields.items()],
                        "finding": "issue_observed"}
    sample = next((line.strip()[:200] for line in text.splitlines() if line.strip()), "")
    return {"summary": "已取得本輪觀測樣本。", "excerpts": [sample] if sample else [],
            "finding": "observation"}
