"""Text sent to the final-answer evidence auditor and correction model."""

from __future__ import annotations

from services.core.chatbot.prompts.system_prompt_config import system_prompt_value


def build_natural_audit_prompt(*, question: str, resolved_question: str,
                          unit: str, evidence: str) -> str:
    clarification = (f"Resolved topic: {resolved_question}\n"
                     if resolved_question and resolved_question != question else "")
    intro = system_prompt_value("final_answer_gate", "json_audit_intro")
    outro = system_prompt_value("final_answer_gate", "json_audit_outro")
    return (
        f"{intro}\n\n"
        f"User question: {question}\n{clarification}"
        f"Statement to audit: {unit.strip()}\n\n"
        f"Visible evidence: \n{evidence}\n\n"
        f"{outro}"
    )


def build_natural_rewrite_prompt(*, question: str, draft: str, reason: str,
                                 readable: str, persona_identity: str) -> str:
    intro = system_prompt_value("final_answer_gate", "natural_rewrite_intro")
    return (
        f"{intro}\n\n"
        f"Persona (identity and style only, not factual evidence): \n"
        f"{persona_identity or 'Not provided'}\n\n"
        f"User question: {question}\nOriginal answer: {draft}\n"
        f"Audit finding: {reason}\n\nVisible evidence: \n{readable}"
    )
