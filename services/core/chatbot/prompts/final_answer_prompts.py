"""Text sent to the final-answer evidence auditor and correction model."""

from __future__ import annotations

from services.core.chatbot.prompts.system_prompt_config import system_prompt_value


def build_natural_audit_prompt(*, question: str, resolved_question: str,
                          unit: str, evidence: str) -> str:
    clarification = (f"這句話接續的話題是：{resolved_question}\n"
                     if resolved_question and resolved_question != question else "")
    intro = system_prompt_value("final_answer_gate", "json_audit_intro")
    outro = system_prompt_value("final_answer_gate", "json_audit_outro")
    return (
        f"{intro}\n\n"
        f"使用者問：{question}\n{clarification}"
        f"待核對的話：{unit.strip()}\n\n"
        f"可見資料：\n{evidence}\n\n"
        f"{outro}"
    )


def build_natural_rewrite_prompt(*, question: str, draft: str, reason: str,
                                 readable: str, persona_identity: str) -> str:
    intro = system_prompt_value("final_answer_gate", "natural_rewrite_intro")
    return (
        f"{intro}\n\n"
        f"人格設定（僅用於身份與語氣，不作劇情證據）：\n"
        f"{persona_identity or '未提供'}\n\n"
        f"使用者問：{question}\n原回答：{draft}\n"
        f"這次審核發現：{reason}\n\n可見資料：\n{readable}"
    )
