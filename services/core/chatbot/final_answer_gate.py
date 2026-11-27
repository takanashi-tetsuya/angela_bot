"""Final response evidence boundary shared by every generated answer route.

The structural checks here prove that every *text unit* was processed.  They
cannot prove that a model found every semantic claim inside a unit, or that a
quoted Episode actually entails a claim; those are measured separately.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from hashlib import sha256
import inspect
import json
import re
from typing import Any

from services.core.chatbot.prompts.final_answer_prompts import (
    build_legacy_audit_prompt, build_legacy_rewrite_prompt,
    build_natural_audit_prompt, build_natural_rewrite_prompt,
)
from services.core.chatbot.llm.engine import Message
from services.core.chatbot.reply_notices import GENERATION_FAILURE_REPLY, SAFE_REPLY, UNSUPPORTED_REPLY, is_addressable_failure_notice, localize_notice
from services.core.chatbot.reply_language import JAPANESE_INSTRUCTION


POLICY_VERSION = "final-answer-gate-f87-readable-json-v1"
MAX_UNITS = 64
MAX_ANSWER_CHARS = 12_000


def _digest(value: Any) -> str:
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def _parse_object(value: Any) -> dict[str, Any]:
    text = str(value or "").strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0]
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def text_units(text: str, max_chars: int = 240) -> list[dict[str, Any]]:
    """Partition the frozen answer without dropping whitespace or punctuation."""
    if max_chars < 32:
        raise ValueError("max_chars must be at least 32")
    units: list[dict[str, Any]] = []
    start = 0
    while start < len(text):
        end = min(len(text), start + max_chars)
        if end < len(text):
            matches = list(re.finditer(r"[。！？!?；;\n]", text[start:end]))
            if matches and matches[-1].end() >= max_chars // 2:
                end = start + matches[-1].end()
        units.append({"id": len(units), "start": start, "end": end, "text": text[start:end]})
        start = end
    assert "".join(unit["text"] for unit in units) == text
    return units


def natural_text_units(text: str, max_chars: int = 320) -> list[dict[str, Any]]:
    """Keep clauses together until a sentence ends; never audit a lone preface."""
    if max_chars < 32:
        raise ValueError("max_chars must be at least 32")
    units: list[dict[str, Any]] = []
    start = 0
    for match in re.finditer(r"[。！？!?；;]+|\n{2,}", text):
        end = match.end()
        while end - start > max_chars:
            cut = start + max_chars
            units.append({"id": len(units), "start": start, "end": cut, "text": text[start:cut]})
            start = cut
        if end > start:
            units.append({"id": len(units), "start": start, "end": end, "text": text[start:end]})
            start = end
    while len(text) - start > max_chars:
        cut = start + max_chars
        units.append({"id": len(units), "start": start, "end": cut, "text": text[start:cut]})
        start = cut
    if start < len(text):
        units.append({"id": len(units), "start": start, "end": len(text), "text": text[start:]})
    assert "".join(unit["text"] for unit in units) == text
    return units


def _natural_scope(question: str) -> str:
    """Conservative local source policy for the reader, not a model instruction."""
    if re.search(r"(?:你|妳)(?:是誰|是谁|叫什麼|叫什么|的身份)", question):
        return "persona"
    if re.search(r"(?:我|你|妳).{0,12}(?:剛才|刚才|剛剛|刚刚|之前|先前|前面|曾經|曾经).{0,20}(?:說|说|提到|回答|告訴|告诉)|(?:記得|记得)我|(?:你記得|你记得|還記得|还记得|上次我們|上次我们)|我.{0,12}(?:喜歡|喜欢|討厭|讨厌|偏好|生日|暗號|暗号)", question):
        return "dialogue"
    return "world"


def _natural_evidence(snapshot: dict[str, Any], question: str,
                      max_chars: int = 8000) -> tuple[str, list[dict[str, Any]]]:
    """Render only readable, admissible evidence; keep identities locally."""
    scope = _natural_scope(question)
    domains = {"world": {"knowledge", "public"},
               "dialogue": {"current_user", "dialogue", "user"},
               "persona": {"persona"}}[scope]
    selected: list[dict[str, Any]] = []
    paragraphs: list[str] = []
    used = 0
    for row in snapshot.get("evidence", []):
        if not isinstance(row, dict) or row.get("domain") not in domains:
            continue
        if scope == "world" and "world_fact" not in row.get("allowed_claim_scopes", []):
            continue
        if scope == "dialogue" and row.get("domain") == "user" and "user_preference" not in row.get("allowed_claim_scopes", []):
            continue
        body = str(row.get("text") or "").strip()
        if not body:
            continue
        if scope == "dialogue":
            if row.get("domain") == "user":
                label = "目前使用者已記錄的私人陳述"
            else:
                who = "使用者" if row.get("role") == "user" else "助理"
                label = f"先前對話中{who}的話"
        elif scope == "persona":
            label = "助理的人格設定"
        else:
            label = "劇情資料摘錄" if row.get("domain") == "knowledge" else "公開資料摘錄"
        paragraph = f"{label}：{body}"
        if used + len(paragraph) > max_chars:
            continue
        paragraphs.append(paragraph)
        selected.append(row)
        used += len(paragraph)
    return ("\n\n".join(paragraphs) if paragraphs else "目前沒有可核對的資料。"), selected


def _locally_nonfactual(unit: str) -> bool:
    """Only unmistakable greetings/uncertainty can bypass an evidence quote."""
    if is_addressable_failure_notice(unit.strip()):
        return True
    normalized = re.sub(r"[\s，,。！!？?～~]+", "", unit)
    return bool(re.fullmatch(
        r"(?:老師)?(?:你好|您好|早安|晚安|我在這裡|我在这里|謝謝|谢谢|對不起|对不起|"
        r"我不知道|我不確定|我不确定|目前無法確認|目前无法确认)", normalized
    )) or normalized == "老師"


def _parse_json_review(response: str, unit: str,
                       selected: list[dict[str, Any]]) -> tuple[str, list[str], str]:
    """Check the audit schema and every cited quote locally."""
    try:
        payload = json.loads(str(response).strip())
    except (TypeError, ValueError):
        return "incomplete", [], "invalid_audit_json"
    if type(payload) is not dict or set(payload) != {"verdict", "quotes", "missing"}:
        return "incomplete", [], "invalid_audit_schema"
    verdict, quotes, missing = payload["verdict"], payload["quotes"], payload["missing"]
    if (type(verdict) is not str or verdict not in ("supported", "unsupported", "nonfactual")
            or type(quotes) is not list or any(type(quote) is not str for quote in quotes)
            or type(missing) is not str):
        return "incomplete", [], "invalid_audit_schema"
    if verdict == "nonfactual":
        if quotes or missing:
            return "incomplete", [], "invalid_nonfactual_audit"
        return ("approved", [], "") if _locally_nonfactual(unit) else (
            "incomplete", [], "nonfactual_claim_not_locally_verified")
    if verdict == "unsupported":
        return "rejected", quotes, "semantic_unsupported"
    if missing or not quotes or any(len(quote.strip()) < 4 for quote in quotes):
        return "incomplete", quotes, "missing_verbatim_evidence"
    if any(not any(quote in str(row.get("text") or "") for row in selected) for quote in quotes):
        return "incomplete", quotes, "quote_not_in_admitted_evidence"
    return "approved", quotes, ""


def _source_row(domain: str, row_id: int, text: str, *, origin: str,
                status: str = "unknown", generation: Any = 0,
                source_hash: str = "", proof_status: str = "",
                role: str = "", locale: str = "unknown") -> dict[str, Any]:
    visible = text[:1200]
    # Discourse evidence cannot be silently promoted to world evidence.
    use = {
        "current_user": ["user_utterance", "user_preference"],
        "dialogue": ["dialogue_utterance"],
        "persona": ["persona_identity"],
    }.get(domain)
    if use is None and domain == "user":
        # Conversation summaries can report what was said, including an old
        # assistant mistake. They are never independent proof of story facts.
        use = (["attributed_knowledge", "user_preference", "dialogue_utterance"]
               if origin == "source" and status in ("observed", "asserted")
               and generation == 0 else ["attributed_knowledge"])
    if use is None:
        use = (["attributed_knowledge"] if origin == "inferred" or generation not in (0, 1)
               or status in ("reported", "speculative", "unknown", "denied")
               else ["attributed_knowledge", "world_fact"])
    return {
        "domain": domain, "id": row_id, "text": visible,
        "origin": origin, "status": status, "generation": generation,
        "source_hash": source_hash, "proof_status": proof_status,
        "role": role, "locale": locale, "allowed_claim_scopes": use,
        "full_source_digest": source_hash or None,
        "full_retrieved_text_digest": sha256(text.encode("utf-8")).hexdigest(),
        "visible_excerpt_digest": sha256(visible.encode("utf-8")).hexdigest(),
        "visible_span": [0, len(visible)], "truncated": len(text) > len(visible),
        "has_more": len(text) > len(visible),
    }


def evidence_snapshot(memory: Any, route: Any, *, current_message: str = "",
                      history_turns: list[dict[str, Any]] | None = None,
                      persona_identity: str = "") -> dict[str, Any]:
    """Build addressable, use-scoped evidence from route and current discourse."""
    raw = getattr(memory, "raw_result", {}) or {}
    domains = raw.get("domains", {}) if isinstance(raw, dict) else {}
    if not isinstance(domains, dict):
        domains = {}
    allowed = [name for name in ("user", "public", "knowledge") if bool(getattr(route, name, False))]
    rows: list[dict[str, Any]] = []
    for domain in allowed:
        part = domains.get(domain, {})
        if not isinstance(part, dict):
            continue
        for row in part.get("evidence_episodes") or []:
            if not isinstance(row, dict):
                continue
            raw_id = row.get("id")
            if type(raw_id) is int:
                row_id = raw_id
            elif isinstance(raw_id, str) and raw_id.isascii() and raw_id.isdecimal():
                row_id = int(raw_id)
            else:
                continue
            if row_id <= 0:
                continue
            item = _source_row(
                domain, row_id, str(row.get("text") or ""),
                origin=str(row.get("evidence_origin") or "unknown"),
                status=str(row.get("epistemic_status") or "unknown"),
                generation=row.get("generation", 0),
                source_hash=str(row.get("source_hash") or ""),
                proof_status=str(row.get("proof_status") or "legacy_unavailable"),
                locale=str(row.get("locale") or "unknown"),
            )
            item["source_key"] = str(row.get("source_key") or "")
            rows.append(item)
    if current_message:
        rows.append(_source_row("current_user", 1, current_message, origin="current_turn", role="user"))
    for turn in history_turns or []:
        if not isinstance(turn, dict) or type(turn.get("id")) is not int or turn["id"] <= 0:
            continue
        role = turn.get("role")
        content = turn.get("content")
        if role not in ("user", "assistant") or not isinstance(content, str):
            continue
        item = _source_row("dialogue", turn["id"], content, origin="conversation_turn", role=role)
        item["timestamp"] = turn.get("timestamp") if isinstance(turn.get("timestamp"), str) else "unknown"
        rows.append(item)
    if persona_identity:
        rows.append(_source_row("persona", 1, persona_identity, origin="configuration"))
    return {"policy": POLICY_VERSION, "allowed_domains": allowed, "evidence": rows}


@dataclass(slots=True)
class FinalGateResult:
    text: str
    state: str
    draft_sha256: str
    approved_text_sha256: str = ""
    approval_context_sha256: str = ""
    audits: list[dict[str, Any]] = field(default_factory=list)
    generation_attempts: list[dict[str, Any]] = field(default_factory=list)
    rewritten: bool = False
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in self.__dataclass_fields__}


class FinalAnswerGate:
    def __init__(self, *, audit_engine: Any, rewrite_engine: Any | None = None,
                 batch_size: int = 8, compact_protocol: bool = False,
                 natural_protocol: bool = True):
        if batch_size < 1 or batch_size > 8:
            raise ValueError("batch_size must be between 1 and 8")
        if not natural_protocol:
            raise ValueError("legacy structured audit prompts are disabled")
        self.audit_engine = audit_engine
        self.rewrite_engine = rewrite_engine
        self.batch_size = batch_size
        self.compact_protocol = compact_protocol
        self.natural_protocol = natural_protocol

    @staticmethod
    def _natural_audit_prompt(*, question: str, resolved_question: str,
                              unit: str, evidence: str) -> str:
        return build_natural_audit_prompt(
            question=question, resolved_question=resolved_question,
            unit=unit, evidence=evidence)

    async def _check_natural(self, *, question: str, resolved_question: str,
                             draft: str, snapshot: dict[str, Any],
                             task_context: str,
                             attempts: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]], str]:
        if len(draft) > MAX_ANSWER_CHARS:
            return "incomplete", [], "answer overflow: character limit"
        units = natural_text_units(draft)
        if not units or len(units) > MAX_UNITS:
            return "incomplete", [], "empty or excessive answer units"
        evidence, selected = _natural_evidence(snapshot, resolved_question or question)
        audits: list[dict[str, Any]] = []
        for unit in units:
            if not unit["text"].strip():
                continue
            if _locally_nonfactual(unit["text"]):
                audits.append({"unit": unit, "state": "approved", "reason": "local_nonfactual",
                               "evidence_quotes": [], "schema_version": POLICY_VERSION})
                continue
            prompt = self._natural_audit_prompt(
                question=question, resolved_question=resolved_question,
                unit=unit["text"], evidence=evidence)
            try:
                response, meta = await self._call(
                    self.audit_engine, [Message(role="user", content=prompt)],
                    stage=f"final_json_audit_{unit['id']}",
                    task_context=task_context, attempts=attempts, expect_json=True)
            except Exception as exc:
                return "error", audits, f"audit call failed: {type(exc).__name__}"
            state, quotes, reason = _parse_json_review(str(response), unit["text"], selected)
            if meta["finish_reason"] != "stop":
                state, reason = "incomplete", "finish_reason"
            audits.append({"unit": unit, "state": state, "reason": reason,
                           "evidence_quotes": quotes,
                           "source_snapshot": snapshot,
                           "shown_source_keys": [(row.get("domain"), row.get("id")) for row in selected],
                           "raw_response": str(response), "raw_sha256": meta["text_sha256"],
                           "schema_version": POLICY_VERSION})
            if state != "approved":
                return state, audits, reason
        return "approved", audits, ""

    @staticmethod
    def _audit_prompt(*, question: str, resolved_question: str, draft: str,
                      snapshot: dict[str, Any], batch: list[dict[str, Any]],
                      batch_id: int, batch_count: int, compact: bool = False) -> str:
        return build_legacy_audit_prompt(
            question=question, resolved_question=resolved_question, draft=draft,
            snapshot=snapshot, batch=batch, batch_id=batch_id,
            batch_count=batch_count, compact=compact)

    async def _call(self, engine: Any, messages: list[Message], *, stage: str,
                    task_context: str, attempts: list[dict[str, Any]],
                    expect_json: bool = False) -> tuple[Any, dict[str, Any]]:
        call = engine.generate_response
        try:
            parameters = inspect.signature(call).parameters
            has_kwargs = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values())
        except (TypeError, ValueError):
            parameters, has_kwargs = {}, False
        kwargs: dict[str, Any] = {}
        if "max_retries" in parameters or has_kwargs:
            kwargs["max_retries"] = 1
        if "task_context" in parameters or has_kwargs:
            kwargs["task_context"] = f"{task_context}:{stage}"
        if "attempt_sink" in parameters:
            kwargs["attempt_sink"] = attempts
        if expect_json and ("request_options" in parameters or has_kwargs):
            kwargs["request_options"] = {"response_format": {"type": "json_object"}}
        request = [{"role": msg.role, "content": msg.content} for msg in messages]
        record: dict[str, Any] = {"stage": stage, "status": "started", "request": request,
                                  "request_sha256": _digest(request), "response": None,
                                  "model": "", "finish_reason": "unknown", "usage": None}
        attempts.append(record)
        try:
            response = await call(messages, **kwargs)
        except BaseException as exc:
            record.update(status="cancelled" if isinstance(exc, asyncio.CancelledError)
                          else "error", error=type(exc).__name__)
            raise
        record.update(status="completed", response=str(response),
                      model=str(getattr(response, "model", "") or ""),
                      finish_reason=str(getattr(response, "finish_reason", "") or "unknown"),
                      usage=getattr(response, "usage", None),
                      text_sha256=sha256(str(response).encode()).hexdigest())
        return response, record

    @staticmethod
    def _validate_batch(parsed: dict[str, Any], batch: list[dict[str, Any]],
                        batch_id: int, snapshot: dict[str, Any]) -> list[dict[str, str]]:
        errors: list[dict[str, str]] = []
        def add(code: str, detail: str) -> None:
            errors.append({"code": code, "detail": detail})
        if type(parsed.get("batch_id")) is not int or parsed["batch_id"] != batch_id:
            add("batch_identity", "batch_id must be the exact integer requested")
        if parsed.get("status") != "complete" or type(parsed.get("status")) is not str:
            add("completion_state", "audit must explicitly complete")
        rows = parsed.get("units")
        if type(rows) is not list or len(rows) != len(batch):
            add("unit_inventory", "missing or extra audited text units")
            return errors
        allowed = {(row["domain"], row["id"]): row for row in snapshot.get("evidence", [])
                   if isinstance(row, dict) and type(row.get("domain")) is str
                   and type(row.get("id")) is int}
        for actual, expected in zip(rows, batch):
            if type(actual) is not dict or any(
                (type(actual.get(key)) is not type(expected[key])) or actual.get(key) != expected[key]
                for key in ("id", "start", "end", "text")
            ):
                add("unit_identity", "audited unit identity differs from frozen text")
                continue
            kind = actual.get("classification")
            claims = actual.get("claims")
            if type(kind) is not str or kind not in ("factual", "nonfactual") or type(claims) is not list:
                add("claim_schema", "invalid classification or claim list")
                continue
            if kind == "factual" and not claims:
                add("claim_inventory", "factual unit without claims")
            if kind == "nonfactual" and claims:
                add("claim_schema", "nonfactual unit contains claims")
            for claim in claims:
                if type(claim) is not dict or type(claim.get("claim")) is not str or not claim["claim"].strip():
                    add("claim_schema", "empty or malformed claim")
                    continue
                begin, end = claim.get("answer_start"), claim.get("answer_end")
                if type(begin) is not int or type(end) is not int or not (expected["start"] <= begin < end <= expected["end"]):
                    add("claim_span", "claim span outside frozen answer unit")
                elif type(claim.get("answer_quote")) is not str or claim["answer_quote"] != expected["text"][begin - expected["start"]:end - expected["start"]]:
                    add("claim_quote", "claim quote differs from frozen answer span")
                ids = claim.get("evidence_ids")
                domain = claim.get("domain")
                supported = claim.get("supported")
                scope = claim.get("claim_scope")
                if type(scope) is not str or scope not in (
                    "world_fact", "attributed_knowledge", "user_utterance", "user_preference",
                    "dialogue_utterance", "persona_identity"
                ):
                    add("claim_scope", "missing or invalid claim scope")
                if type(supported) is not bool or type(ids) is not list or type(domain) is not str or any(type(value) is not int for value in ids):
                    add("support_schema", "invalid support decision or evidence reference type")
                elif supported and (not ids or any((domain, value) not in allowed for value in ids)):
                    add("evidence_reference", "supported claim lacks admitted evidence")
                elif supported and type(scope) is str and any(
                    scope not in allowed[(domain, value)].get("allowed_claim_scopes", []) for value in ids
                ):
                    add("evidence_use", "evidence cannot support this claim scope")
                elif not supported:
                    add("semantic_unsupported", "unsupported claim")
        violations = parsed.get("violations")
        if type(violations) is not list:
            add("violation_schema", "invalid violations field")
        elif violations:
            add("semantic_violation", "auditor reported violations")
        return errors

    @staticmethod
    def _normalize_compact(parsed: dict[str, Any], batch: list[dict[str, Any]]) -> dict[str, Any]:
        """Resolve unique verbatim quotes locally; ambiguous quotes remain invalid."""
        normalized = json.loads(json.dumps(parsed, ensure_ascii=False))
        rows = normalized.get("units")
        if type(rows) is not list:
            return normalized
        by_id = {unit["id"]: unit for unit in batch}
        for row in rows:
            if type(row) is not dict or type(row.get("id")) is not int:
                continue
            expected = by_id.get(row["id"])
            if expected is None:
                continue
            row.update(start=expected["start"], end=expected["end"], text=expected["text"])
            for claim in row.get("claims", []) if type(row.get("claims")) is list else []:
                if type(claim) is not dict or type(claim.get("answer_quote")) is not str:
                    continue
                quote = claim["answer_quote"]
                if not quote or expected["text"].count(quote) != 1:
                    continue
                start = expected["text"].index(quote) + expected["start"]
                claim.update(answer_start=start, answer_end=start+len(quote))
        return normalized

    async def _check(self, *, question: str, resolved_question: str, draft: str,
                     snapshot: dict[str, Any], task_context: str,
                     attempts: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]], str]:
        if len(draft) > MAX_ANSWER_CHARS:
            return "incomplete", [], "answer overflow: character limit"
        units = text_units(draft)
        if not units:
            return "incomplete", [], "empty answer"
        if len(units) > MAX_UNITS:
            return "incomplete", [], "answer overflow: pending text units"
        batches = [units[i:i + self.batch_size] for i in range(0, len(units), self.batch_size)]
        audits: list[dict[str, Any]] = []
        for batch_id, batch in enumerate(batches):
            prompt = self._audit_prompt(question=question, resolved_question=resolved_question,
                                        draft=draft, snapshot=snapshot, batch=batch,
                                        batch_id=batch_id, batch_count=len(batches),
                                        compact=self.compact_protocol)
            try:
                response, meta = await self._call(self.audit_engine, [Message(role="user", content=prompt)],
                                                  stage=f"final_audit_{batch_id}", task_context=task_context,
                                                  attempts=attempts)
            except Exception as exc:
                return "error", audits, f"audit call failed: {type(exc).__name__}"
            raw_parsed = _parse_object(response)
            parsed = self._normalize_compact(raw_parsed, batch) if self.compact_protocol else raw_parsed
            errors = self._validate_batch(parsed, batch, batch_id, snapshot)
            if meta["finish_reason"] != "stop":
                errors.append({"code": "finish_reason", "detail": f"audit finish reason: {meta['finish_reason']}"})
            audits.append({"batch_id": batch_id, "unit_ids": [u["id"] for u in batch],
                           "errors": errors, "raw_sha256": meta["text_sha256"],
                           "raw_response": str(response), "raw_parsed_response": raw_parsed,
                           "parsed_response": parsed,
                           "source_snapshot": snapshot, "schema_version": POLICY_VERSION})
            if errors:
                structural = any(error["code"] not in ("semantic_unsupported", "semantic_violation")
                                 for error in errors)
                state = "incomplete" if structural else "rejected"
                return state, audits, "; ".join(e["code"] for e in errors[:4])
        return "approved", audits, ""

    async def enforce(self, *, question: str, draft: str, memory: Any, route: Any,
                      task_context: str, history_scope: str = "", resolved_question: str = "",
                      history_turns: list[dict[str, Any]] | None = None,
                      persona_identity: str = "", persona_fallback_address: str = "",
                      attempts_sink: list[dict[str, Any]] | None = None,
                      input_locale: str = "unknown", truth_source: str = "retrieved_episode",
                      output_language: str = "unknown") -> FinalGateResult:
        attempts = attempts_sink if attempts_sink is not None else []
        snapshot = evidence_snapshot(memory, route, current_message=question,
                                     history_turns=history_turns, persona_identity=persona_identity)
        snapshot["language_contract"] = {"input_locale": input_locale,
                                          "truth_source": truth_source,
                                          "output_language": output_language}
        if history_scope and not history_turns:
            snapshot["unstructured_history_context"] = history_scope
        draft_hash = sha256(draft.encode()).hexdigest()
        def context_hash(text: str) -> str:
            return _digest({"question": question, "resolved_question": resolved_question,
                            "source_policy": snapshot, "final_text_sha256": sha256(text.encode()).hexdigest()})
        check = self._check_natural if self.natural_protocol else self._check
        state, audits, reason = await check(question=question,
                                                   resolved_question=resolved_question or question,
                                                   draft=draft, snapshot=snapshot,
                                                   task_context=task_context, attempts=attempts)
        if state == "approved":
            return FinalGateResult(draft, "approved", draft_hash, draft_hash, context_hash(draft), audits, attempts)
        if self.rewrite_engine is not None and state == "rejected":
            instruction = build_legacy_rewrite_prompt(
                question=question, resolved_question=resolved_question,
                draft=draft, reason=reason, snapshot=snapshot)
            if self.natural_protocol:
                readable, _ = _natural_evidence(snapshot, resolved_question or question)
                instruction = build_natural_rewrite_prompt(
                    question=question, draft=draft, reason=reason,
                    readable=readable, persona_identity=persona_identity)
            if output_language == "ja":
                instruction += "\n" + JAPANESE_INSTRUCTION
            try:
                rewritten, meta = await self._call(self.rewrite_engine, [Message(role="user", content=instruction)],
                                                   stage="final_rewrite", task_context=task_context,
                                                   attempts=attempts)
                if meta["finish_reason"] == "stop" and str(rewritten).strip():
                    revised = str(rewritten)
                    second_state, second_audits, second_reason = await check(
                        question=question, resolved_question=resolved_question or question,
                        draft=revised, snapshot=snapshot, task_context=task_context, attempts=attempts)
                    audits.extend(second_audits)
                    if second_state == "approved":
                        return FinalGateResult(revised, "approved", draft_hash, sha256(revised.encode()).hexdigest(), context_hash(revised), audits, attempts, True)
                    state = second_state
                    reason = second_reason
            except Exception as exc:
                state = "error"
                reason = f"rewrite failed: {type(exc).__name__}"
        fallback = UNSUPPORTED_REPLY if state == "rejected" else SAFE_REPLY
        fallback = localize_notice(fallback, output_language)
        address = persona_fallback_address.strip()[:32]
        if address and "\n" not in address:
            fallback = address + "，" + fallback
        return FinalGateResult(fallback, state, draft_hash, "", context_hash(fallback), audits, attempts, False, reason)
