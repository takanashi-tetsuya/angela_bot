"""Owner-scoped history of tool receipts and recorded character work."""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from time import time

from services.core.chatbot.context_compaction import estimate_tokens, summarize_command_output
from services.core.chatbot.conversation import ChatTurn
from services.core.personal_dialogue_turn import DialogueRead


LOG = logging.getLogger(__name__)


def _record(label, fields):
    return label + " (reference data)\n" + json.dumps(fields, ensure_ascii=False, separators=(",", ":"))


def writer_history(host, turn):
    request = turn.request
    identity, session = request.identity, request.session_key
    if host.sessions.agent_archive_scope(identity, session) is None:
        return turn.messages[:-1]
    try:
        history = host.sessions.agent_history(identity, session, turn.messages[:-1])
    except (OSError, sqlite3.Error):
        LOG.warning("Agent archive unavailable for this request", exc_info=True)
        history = turn.messages[:-1]
    runtime = getattr(request.character_life, "runtime", None)
    store = getattr(runtime, "store", None)
    if store is not None and getattr(runtime, "active", False) is True:
        desktop = identity.platform == "desktop"
        for receipt in store.research_history():
            history.append(ChatTurn("user", "ANGELA RESEARCH RECEIPT (reference data)\n" + receipt.text,
                                    "research:" + receipt.id, added_at=receipt.at))
        for note in store.agent_notes():
            if desktop or store.remote_text_allowed(note.id):
                history.append(ChatTurn("user", _record("ANGELA REFLECTION", {
                    "kind": note.kind, "text": note.text, "source_ids": note.links,
                }), "note:" + note.id, added_at=note.at))
        if desktop and getattr(runtime, "work", None) is not None:
            for row in runtime.work.agent_runs():
                history.append(ChatTurn("user", _record("ANGELA SELF-SCHEDULED WORK", {
                    "actor": "Angela", "trigger": "self_scheduled_time",
                    "task_id": row["id"], "kind": row["kind"], "goal": row["goal"],
                    "run": row["run"], "disposition": row["disposition"], "result": row["checkpoint"],
                }), f"work:{row['id']}:{row['run']}", added_at=row["created_at"]))
    return sorted(history, key=lambda item: item.added_at if item.recorded_at is None else item.recorded_at)


def recall_activity(host, turn, query):
    request = turn.request
    if host.sessions.agent_archive_scope(request.identity, request.session_key) is None:
        return []
    terms = tuple(set(re.findall(r"[\w-]{2,}", query.casefold())))
    if not terms:
        return []
    matches = []
    for row in reversed(writer_history(host, turn)):
        if not row.message_id.startswith(("action:", "note:", "work:", "research:")):
            continue
        text = row.content.casefold()
        match_count = sum(term in text or term in row.message_id.casefold() for term in terms)
        if match_count:
            matches.append((match_count, row))
    results = []
    for _, row in sorted(matches, key=lambda match: match[0], reverse=True)[:3]:
        excerpt, _ = summarize_command_output(row.content, max_tokens=480)
        results.append({"id": row.message_id, "recorded_at": row.history_timestamp, "evidence": excerpt})
    return results


def tool_activity_recorder(host, turn):
    request = turn.request
    if (not request.character_life or not request.character_life.allows(request.identity, request.session_key)
            or request.public_group_context or request.web is not None or request.voice_turn
            or request.allowed_scopes is not None or request.source_text != request.text):
        return None
    scope = host.sessions.agent_archive_scope(request.identity, request.session_key)
    if scope is None:
        return None
    source = turn.messages[-1]
    source_at = source.added_at if source.recorded_at is None else source.recorded_at
    store = host.sessions.recent_store

    thought_count = 0

    def record(outcome, assistant_content):
        nonlocal thought_count
        if outcome is None:
            thought_count += 1
            activity_id = f"reflection:{turn.delivery_id}:{thought_count}"
            payload = {"kind": "private_reflection", "trigger_id": source.message_id, "text": assistant_content}
        else:
            intent = outcome.intent
            activity_id = f"action:{turn.delivery_id}:{intent.call_id}"
            arguments = intent.values
            if intent.capability is DialogueRead.WORKSPACE_WRITE and isinstance(arguments, dict):
                path, contents = arguments.get("path"), arguments.get("content")
                arguments = {"path": path[:240] if isinstance(path, str) else None,
                             "content_bytes": len(contents.encode("utf-8", errors="replace")) if isinstance(contents, str) else None}
            payload = {"tool": intent.capability.value, "call_id": intent.call_id,
                       "trigger_id": source.message_id, "arguments": arguments, "result": outcome.result}
            if isinstance(assistant_content, str) and assistant_content.strip() and "<think>" not in assistant_content.casefold():
                payload["intention"] = assistant_content.strip()[:480]
            rendered_result = json.dumps(outcome.result, ensure_ascii=False)
            if estimate_tokens(rendered_result) > 1536:
                excerpt, _ = summarize_command_output(rendered_result, max_tokens=1200)
                identifiers = ("status", "reason", "denial_reason", "execution_id", "exit_code")
                payload["result"] = {key: outcome.result[key] for key in identifiers if key in outcome.result}
                payload["result"].update(excerpt=excerpt, truncated_for_context=True)
        try:
            store.record_agent_activity(scope, source.message_id, activity_id,
                                        at=time(), source_at=source_at,
                                        content=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                                        desktop_only=request.identity.platform == "desktop")
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            LOG.warning("Could not record tool activity", exc_info=True)

    return record
