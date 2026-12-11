"""Read-only research within one character wake."""
from __future__ import annotations

import json
import os
import re
from uuid import uuid4

from services.core.chatbot.web_page import page_url, read_page
from services.core.chatbot.web_search import WebSearchError, search_web

from .deliberation import ThoughtContext
from .model import ResearchRequest


MAX_RESEARCH_STEPS = 2


def research_tools():
    if os.getenv("ANGELA_AUTO_PUBLIC_LOOKUP", "1").strip().casefold() in {"0", "false", "off", "no"}:
        return ("recall_notes",)
    return ("recall_notes", "search_web", "read_webpage")


async def research_step(store, context: ThoughtContext, request: ResearchRequest, pages: dict):
    """Record an actual tool outcome and expose it as evidence on the same wake."""
    target = request.target.strip()
    source = "research.public" if request.action != "recall_notes" else "research.local"
    result = {"action": request.action, "target": target, "status": "denied"}
    rows = []
    if request.action in context.request["research_tools"] and target and target.isprintable():
        try:
            if request.action == "recall_notes":
                rows = store.research_notes(target)
                result.update(status="ok" if rows else "empty", notes=[note.id for note in rows])
            elif request.action == "search_web" and not re.search(r"https?://|@|\b\d{7,}\b", target, re.I):
                matches = []
                for item in (await search_web(target))[:4]:
                    if not page_url(item.url):
                        continue
                    number = str(len(pages) + 1)
                    pages[number] = item.url
                    matches.append({"id": number, "title": item.title[:150], "excerpt": item.excerpt[:350], "url": item.url[:400]})
                result.update(status="ok" if matches else "empty", matches=matches)
            elif request.action == "read_webpage" and target in pages:
                page = await read_page(pages[target])
                if page.get("url") == pages[target] and isinstance(page.get("text"), str) and page["text"].strip():
                    result.update(status="ok", title=str(page.get("title", ""))[:150],
                                  excerpt=page["text"][:1800], url=pages[target][:400])
                else:
                    result["status"] = "unavailable"
        except (WebSearchError, OSError, ValueError, RuntimeError, TimeoutError):
            result["status"] = "unavailable"
    text = json.dumps(result, ensure_ascii=False)
    receipt_id = store.append_event(source, uuid4().hex, "research.receipt", text,
                                    audience="shareable" if source == "research.public" and result["status"] == "ok" else "local")
    receipt = store.research_event(receipt_id)
    if receipt is None:
        raise RuntimeError("Research receipt is no longer available")
    snapshot = context.snapshot
    known = set(context.refs.values())
    new_notes = [note for note in rows if note.id not in known]
    context.snapshot = snapshot.model_copy(update={"cursor": max(snapshot.cursor, receipt.seq),
        "events": [*snapshot.events, receipt],
        "notes": [*snapshot.notes, *new_notes], "pending_events": [*snapshot.pending_events, receipt_id]})
    observations = context.request.setdefault("research_observations", [])
    for record, kind, value in [(receipt, "research_receipt", receipt.text),
                                *((note, "authored_note", note.text) for note in new_notes)]:
        alias = f"research{len(observations) + 1}"
        context.refs[alias] = record.id
        observations.append({"id": alias, "evidence_type": kind, "text": value})
