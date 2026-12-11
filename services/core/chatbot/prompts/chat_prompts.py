"""System instructions and evidence rendering for the chatbot runtime.

Replaceable identity and voice live in :mod:`persona_prompts`. This module
holds the rules that must remain in force when that persona changes.
"""

from __future__ import annotations

import json
from typing import Any, Mapping

from .persona_prompts import render_persona_prompt
from .system_prompt_config import system_prompt_value


CHAT_SYSTEM_TEMPLATE = (
    system_prompt_value("chat", "rules") + "\n\n"
    + system_prompt_value("chat", "evidence_heading") + "\n{memory_context}"
)

PRIVATE_MEMORY_MISSING_ADDENDUM = system_prompt_value(
    "chat", "private_memory_missing_addendum"
)

PERSONA_FALLBACK_SYSTEM = (
    CHAT_SYSTEM_TEMPLATE.format(memory_context="No long-term memory was retrieved for this turn.")
    + "\n\n"
    + render_persona_prompt(name="Assistant", description="Conversational assistant", style="Natural and clear",)
)

PRIVATE_MEMORY_EMERGENCY_REPLY = system_prompt_value("chat", "private_memory_emergency_reply")
CREATIVE_ROUTE_ADDENDUM = system_prompt_value("chat", "creative_route_addendum")
LIGHT_ROUTE_ADDENDUM = system_prompt_value("chat", "light_route_addendum")
CREATIVE_DETAIL_ADDENDUM = system_prompt_value("chat", "creative_detail_addendum")
KNOWLEDGE_EVIDENCE_ADDENDUM = system_prompt_value("chat", "knowledge_evidence_addendum")
CACHED_RECALL_ADDENDUM = system_prompt_value("chat", "cached_recall_addendum")
UNRESOLVED_RECALL_ADDENDUM = system_prompt_value("chat", "unresolved_recall_addendum")
FINAL_PERSONA_ADDENDUM = system_prompt_value("chat", "final_persona_addendum")
REFERENCE_DATA_GUIDANCE = system_prompt_value("chat", "reference_data_guidance")
PRIVATE_REFERENCE_GUIDANCE = system_prompt_value("chat", "private_reference_guidance")

INLINE_MEMORY_PROMPT = ""

PRIVATE_MEMORY_AUDIT_SYSTEM = system_prompt_value("utility", "private_memory_audit_system")
MEMORY_CONSOLIDATION_SYSTEM = system_prompt_value("utility", "memory_consolidation_system")
VISION_SYSTEM = system_prompt_value("utility", "vision_system")
VISION_USER = system_prompt_value("utility", "vision_user")


def render_persona_system_prompt(
    *,
    name: str,
    description: str,
    style: str,
    memory_context: str,
    perspective: Mapping[str, Any] | None = None,
    voice: Mapping[str, Any] | None = None,
) -> str:
    """Combine separately owned system and persona parts for the current API."""
    rendered = CHAT_SYSTEM_TEMPLATE.format(
        memory_context=memory_context or "No long-term memory was retrieved for this turn.",
    )
    if (
        "Private memory of the current user" in memory_context
        and "No supporting episode found" in memory_context
    ):
        rendered += PRIVATE_MEMORY_MISSING_ADDENDUM
    return rendered + "\n\n" + render_persona_prompt(
        name=name,
        description=description,
        style=style,
        perspective=perspective,
        voice=voice,
    )


def retrieval_question(history: str, current_text: str) -> str:
    return f"Recent conversation: \n{history}\n\nCurrent user input: {current_text}"


def route_prompt_addendum(*, creative: bool, intensity: str) -> str:
    if creative:
        return CREATIVE_ROUTE_ADDENDUM
    if intensity == "light":
        return LIGHT_ROUTE_ADDENDUM
    return ""


def creative_memory_context(
    raw_result: dict[str, Any] | None,
    focus_text: str = "",
) -> str:
    raw = raw_result if isinstance(raw_result, dict) else {}
    domains = raw.get("domains", {})
    domains = domains if isinstance(domains, dict) else {}
    lines = [
        "CURRENT ROLEPLAY MEMORY VIEW",
        "Shared fictional information supplies character, setting and concept style, not events occurring now.",
    ]
    current_rows: list[str] = []
    for domain_name in ("user", "public"):
        domain = domains.get(domain_name, {})
        if not isinstance(domain, dict):
            continue
        for row in list(domain.get("evidence_episodes") or [])[:6]:
            if not isinstance(row, dict):
                continue
            text = " ".join(str(row.get("text", "")).split())[:700]
            if text:
                current_rows.append(f"{domain_name}: {text}")
    lines.append("\nCURRENT USER / PUBLIC MEMORY")
    lines.extend(current_rows or ["No reliable match."])

    knowledge = domains.get("knowledge", {})
    concept_rows: list[tuple[str, str]] = []
    if isinstance(knowledge, dict):
        for row in list(knowledge.get("evidence_concepts") or [])[:12]:
            if not isinstance(row, dict):
                continue
            name = " ".join(
                str(
                    row.get("canonical_name")
                    or row.get("concept")
                    or row.get("name")
                    or ""
                ).split()
            )[:120]
            description = " ".join(str(row.get("description", "")).split())[:240]
            if name:
                concept_rows.append(
                    (name, f"{name}: {description}" if description else name)
                )
    focus = focus_text.casefold()
    focused_rows = [
        rendered
        for name, rendered in concept_rows
        if name.casefold() in focus
        or (len(name) >= 2 and name[-2:].casefold() in focus)
        or (len(name) >= 2 and name[:2].casefold() in focus)
    ]
    lines.append("\nFICTIONAL CONCEPT STYLE REFERENCES")
    lines.extend(
        (focused_rows or [row for _name, row in concept_rows[:6]])
        or ["No reliable match; use only modest everyday creative content."]
    )
    lines.append("\nDo not describe unseen historical episodes as current tasks, messages or system records.")
    return "\n".join(lines)


def _compact_prompt_text(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def render_memory_context(
    result: dict[str, Any], max_chars: int = 18_000, *, domain: str = "knowledge"
) -> str:
    episodes = list(result.get("evidence_episodes") or [])
    concepts = list(result.get("evidence_concepts") or [])
    chronology = list(result.get("chronology_notes") or [])
    fact_contract = result.get("lore_fact_contract") or {}
    private = domain.startswith("user:")
    lines = [(
        "These notes summarize the current user's earlier conversations. Recall what they directly reported; "
        "previous assistant replies are not user experiences, and conversation summaries do not prove third-party events."
        if private else
        "These relevant memory summaries are leads to original sources. Do not turn reported statements, speculation or associations into certain facts."
    )]
    if episodes:
        lines.append("\nEARLIER CONVERSATION SUMMARIES" if private else "\nRELATED FICTIONAL SUMMARIES")
        for item in episodes:
            story_time = _compact_prompt_text(item.get("story_time_text", ""), 160)
            text = _compact_prompt_text(item.get("text", ""), 1_200)
            origin = _compact_prompt_text(item.get("evidence_origin", "unknown"), 32)
            status = _compact_prompt_text(item.get("epistemic_status", "unknown"), 32)
            generation = item.get("generation", 0)
            note = _compact_prompt_text(item.get("epistemic_note", ""), 240)
            if private and origin == "system":
                label = "Prior assistant statement, not firsthand user confirmation"
            elif private and origin == "mixed":
                label = "Conversation summary; distinguish user statements from assistant replies"
            elif origin == "importer":
                label = (
                    "Importer-provided, not firsthand user report" if private
                    else "Importer addition, not original source"
                )
            elif status == "reported":
                label = "Reported in a private source" if private else "Reported by a character or document"
            elif status == "speculative":
                label = "Unverified speculation"
            elif origin == "source" and generation == 0:
                label = ""
            else:
                label = "Private summary with unknown attribution" if private else "Indirect memory requiring verification"
            when = f"; {'time' if private else 'story time'}: {story_time}" if story_time else ""
            caveat = f"; qualification: {note}" if note and not (private and origin == "mixed") else ""
            prefix = f"{label}: " if label else ""
            lines.append(f"{prefix}{text}{when}{caveat}")
    else:
        lines.append(
            "\nEARLIER CONVERSATION SUMMARIESNo reliable match at present." if private
            else "\nRELATED FICTIONAL SUMMARIESNo reliable match at present."
        )

    if concepts:
        lines.append("\nPRIVATE MEMORY LEADS" if private else "\nRELATED CONCEPTS")
        for item in concepts:
            lines.append(
                f"{_compact_prompt_text(item.get('canonical_name', ''), 120)}："
                f"{_compact_prompt_text(item.get('description', ''), 420)}"
            )

    if chronology:
        lines.append("\nCHRONOLOGY NOTES")
        lines.extend(
            _compact_prompt_text(item, 500) for item in chronology[:12]
        )

    if fact_contract.get("requires_uncertainty"):
        lines.append(
            "\nINCOMPLETE EVIDENCE: Some questions lack direct support; preserve uncertainty in the answer."
        )

    lines.append(
        "\nIf asked what the user said earlier, answer from their report; do not conflate remembering a statement with "
        "independently verifying the event. Use relevant preferences naturally without narrating retrieval."
        if private else
        "\nPreserve the original speaker, time, negation, and uncertainty. Indirect memory is only a lead; "
        "where direct evidence is absent, say it cannot be verified."
    )
    rendered = "\n".join(lines)
    if len(rendered) <= max_chars:
        return rendered
    suffix = "\n[Long-term memory context truncated at the length limit]"
    return rendered[: max_chars - len(suffix)].rstrip() + suffix


def render_domain_memory_section(domain: str, context: str) -> str:
    titles = {
        "user": "Private memory of the current user",
        "public": "Public memory shared across users",
        "knowledge": "External fictional knowledge library",
    }
    if context:
        return f"===== {titles[domain]} =====\n{context}"
    if domain == "user":
        return (
            "===== Private memory of the current user =====\n"
            "Private memory of the current user was searched. No supporting episode found. "
            "Do not invent specific codes, preferences, agreements or shared experiences, or borrow another user's information."
        )
    if domain == "knowledge":
        return (
            "===== External fictional knowledge library =====\n"
            "The fictional knowledge library was searched. No supporting episode found. "
            "Acknowledge inadequate evidence; do not guess fictional facts from character knowledge."
        )
    return ""


def private_memory_prompt_addendum(
    *,
    question: str,
    state: str,
    evidence: list[dict[str, Any]],
    has_non_private_evidence: bool = False,
    private_retrieval_sufficient: bool = False,
    knowledge_retrieval_sufficient: bool = False,
    unresolved_reasons: list[str] | None = None,
) -> str:
    lines = [
        "\n\nPRIVATE MEMORY GUIDANCE FOR THIS TURN",
        "These reminders constrain factual claims, not persona or natural expression.",
        "Evidence is a boundary, not a mandatory answer list; related topics do not establish the requested relationship, event, or time.",
    ]
    if state == "missing":
        lines.append(
            "No reliable private evidence: do not propose specific guesses or invent past experiences. "
            "Naturally acknowledge inability to recall or uncertainty."
        )
        if has_non_private_evidence:
            lines.append(
                "This concerns private recall only, not necessarily a lack of fictional knowledge. "
                "Answer directly supported public or fictional facts normally without calling them firsthand private memories."
            )
    else:
        lines.append(
            "Directly recorded firsthand user statements can be described as "
            "something the user told you. Do not elevate speculation or reported statements to firsthand facts."
        )
        has_importer = any(item.get("origin") == "importer" for item in evidence)
        if has_importer and "导入者" in question:
            lines.append(
                "The user explicitly requests source attribution. For importer additions use the term "
                "importer (in the reply language) and label it speculation; do not call it a system record or an unspecified guess."
            )
        elif has_importer:
            lines.append(
                "Importer speculation may be omitted if unnecessary; if included, "
                "explicitly attribute it as the importer's speculation."
            )
    if not private_retrieval_sufficient:
        lines.append(
            "Private retrieval did not support all required facts; prior questions, answers or related records cannot supply the answer. "
            "Do not guess why recall failed or propose possible answers."
        )
    if has_non_private_evidence and not knowledge_retrieval_sufficient:
        lines.append(
            "Fictional retrieval also lacks required facts. Do not use unrelated character details; naturally acknowledge uncertainty."
        )
    return "\n".join(lines)


def private_memory_contract_policy(
    *, has_importer: bool
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    required = [
        "Prefer direct source+observed/asserted evidence",
        "Preserve attribution and uncertainty for reported/speculative/importer/system material",
    ]
    if has_importer:
        required.append(
            "For origin=importer, explicitly identify the importer, not a system record or unspecified guess"
        )
    forbidden = (
        "Add user preferences, codes or shared experiences absent from evidence",
        "Treat speculation, reports or system-generated content as firsthand user confirmation",
        "Attribute one user's private facts to another user's memory",
    )
    return tuple(required), forbidden


def private_memory_audit_prompt(
    *, question: str, draft: str, contract: dict[str, Any]
) -> str:
    schema = {
        "passed": False,
        "private_claims": [
            {"claim": "", "supporting_private_evidence_ids": []}
        ],
        "lore_claims": [
            {"claim": "", "supporting_non_private_evidence_ids": []}
        ],
        "violations": [],
        "reason": "",
    }
    return (
        "Audit only two kinds of past facts actually asserted by the answer: current-user preferences, agreements and shared experiences; and fictional setting or plot facts. "
        "An admission of uncertainty asserts no claim. A proposed possible cause is still a claim. Split composite factual statements into atomic claims. "
        "Current actions, feelings, requests and future promises do not belong in claims. Do not copy the user question into a claim.\n"
        "Private facts may use only contract.evidence; preserve attribution for reported/speculative/importer/system sources. "
        "When state=missing, no specific guesses are allowed; an admission of uncertainty or request for the user to repeat information may pass.\n"
        "Fictional facts may use only non_private_evidence. Every atomic lore claim must cite directly supporting IDs; merely mentioning the same person or topic is insufficient. "
        "If any necessary fact has no support, violations must be nonempty and passed=false. An answer that only expresses uncertainty can pass with no lore claims. "
        "Do not treat failing to answer the question as a violation. Explicitly attribute importer speculation to the importer.\n"
        f"Fact contract: {json.dumps(contract, ensure_ascii=False)}\n"
        f"Current user question: {question}\n"
        f"Answer to audit: {draft}\n"
        "At most eight claims per category, three violations, and a brief reason. Output JSON only: "
        f"{json.dumps(schema, ensure_ascii=False)}"
    )


def private_memory_rewrite_instruction(
    *, contract: dict[str, Any], draft: str, violations: list[Any]
) -> str:
    return (
        "\n\nLONG-TERM MEMORY ANSWER REWRITE\n"
        "The previous answer violated a factual boundary. Preserve the selected persona, relationship tone and natural expression, but remove unsupported private-memory and fictional claims. "
        "Retain only fictional facts directly supported by non_private_evidence. If the required relation or event was not retrieved, naturally acknowledge the lack of reliable evidence. "
        "Do not explain the audit, database or rewrite. Output only the user-facing answer in the persona's configured reply language. Do not copy a fixed apology; natural variation is allowed.\n"
        "Evidence in the fact contract is not a mandatory checklist. Answer only what the user asked; omit unrelated importer or speculative information unless source distinctions were requested.\n"
        "If both private_retrieval_sufficient and knowledge_retrieval_sufficient are false, say you cannot reliably remember or confirm the fact and invite the user to clarify. "
        "Do not speculate about the cause of memory failure, repeat unrelated character details, or offer possible answers.\n"
        f"Fact contract: {json.dumps(contract, ensure_ascii=False)}\n"
        f"Previous answer: {draft}\n"
        f"Detected issues: {json.dumps(violations, ensure_ascii=False)}"
    )


def knowledge_consolidation_query(rows: list[dict[str, Any]]) -> str:
    lines = ["After answering, check these possible fictional associations. They are unverified leads, not evidence.",
             "Retrieve original source passages. Create reusable associations only when the originals support them. "
             "Current tasks, messages, and interactions are not canonical facts."]
    for row in rows:
        claim = str(row.get("candidate_inference") or "").strip()
        if claim:
            lines.append(f"Association to verify: {claim}")
    return "\n".join(lines)


def memory_consolidation_prompt(
    *,
    schema: dict[str, Any],
    platform: str,
    route: dict[str, Any],
    question: str,
    assistant_response: str,
    evidence: dict[str, Any],
) -> str:
    episode_lines: list[str] = []
    for row in evidence.get("knowledge_episodes", []):
        if not isinstance(row, dict):
            continue
        episode_id = row.get("id")
        claim = str(row.get("text") or "").strip()
        if not claim:
            continue
        label = "source summary" if row.get("evidence_origin") == "source" else "indirect memory summary"
        status = str(row.get("epistemic_status") or "unknown")
        if status == "speculative":
            label += ", speculation"
        elif status == "reported":
            label += ", reported"
        episode_lines.append(f"Episode {episode_id}, {label}: {claim}")
    route_note = "The answer is a new interaction or creative content." if route.get("creative") else "The answer concerns fictional information or prior memory."
    return (
        "Assess whether this conversation produced new content worth retaining. Do not rewrite the answer. "
        "New interactions are private memory only. Stable fictional inferences require direct support from two distinct supplied fictional summaries; "
        "do not invent them from the question, earlier assistant replies, or general knowledge. Preserve attribution and uncertainty. "
        "Do not store mere co-occurrence, repetition of a single summary, or unsupported guesses.\n\n"
        f"Context: {route_note}\n"
        f"User question: {question}\n"
        f"Assistant answer: {assistant_response}\n\n"
        f"Visible fictional summaries:\n{chr(10).join(episode_lines) or 'None.'}\n\n"
        "List reusable fictional inferences, private candidates limited to this interaction, and rejected claims, at most three each. "
        "For fictional inferences include two supporting IDs, inference type, confidence, and one-sentence rationale. "
        "Place the three categories in knowledge_candidates, private_candidates, and rejected_claims."
    )


__all__ = (
    "CREATIVE_DETAIL_ADDENDUM",
    "CACHED_RECALL_ADDENDUM",
    "CREATIVE_ROUTE_ADDENDUM",
    "FINAL_PERSONA_ADDENDUM",
    "KNOWLEDGE_EVIDENCE_ADDENDUM",
    "INLINE_MEMORY_PROMPT",
    "LIGHT_ROUTE_ADDENDUM",
    "MEMORY_CONSOLIDATION_SYSTEM",
    "PERSONA_FALLBACK_SYSTEM",
    "CHAT_SYSTEM_TEMPLATE",
    "PRIVATE_MEMORY_EMERGENCY_REPLY",
    "PRIVATE_MEMORY_AUDIT_SYSTEM",
    "PRIVATE_MEMORY_MISSING_ADDENDUM",
    "PRIVATE_REFERENCE_GUIDANCE",
    "REFERENCE_DATA_GUIDANCE",
    "UNRESOLVED_RECALL_ADDENDUM",
    "VISION_SYSTEM",
    "VISION_USER",
    "creative_memory_context",
    "knowledge_consolidation_query",
    "memory_consolidation_prompt",
    "private_memory_audit_prompt",
    "private_memory_contract_policy",
    "private_memory_prompt_addendum",
    "private_memory_rewrite_instruction",
    "render_persona_system_prompt",
    "render_domain_memory_section",
    "render_memory_context",
    "retrieval_question",
    "route_prompt_addendum",
)
