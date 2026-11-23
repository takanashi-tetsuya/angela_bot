"""Text sent to the final-answer evidence auditor and correction model."""

from __future__ import annotations

import json
from typing import Any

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


def build_legacy_audit_prompt(*, question: str, resolved_question: str, draft: str,
                  snapshot: dict[str, Any], batch: list[dict[str, Any]],
                  batch_id: int, batch_count: int, compact: bool = False) -> str:
    schema = {"batch_id": batch_id, "status": "complete", "units": [{"id": 0, "start": 0, "end": 1, "text": "", "classification": "factual", "claims": [{"claim": "", "claim_scope": "world_fact", "answer_start": 0, "answer_end": 1, "answer_quote": "", "domain": "knowledge", "evidence_ids": [1], "supported": True}]}], "violations": []}
    if compact:
        schema["units"][0].pop("start")
        schema["units"][0].pop("end")
        schema["units"][0].pop("text")
        schema["units"][0]["claims"][0].pop("answer_start")
        schema["units"][0]["claims"][0].pop("answer_end")
    return (
        "逐单元审查下列已经冻结的最终答复。"
        + ("只返回每个 unit 的 id，不要重复 start/end/text；每个 claim 只返回逐字 answer_quote，不要自行计算 offset。"
           if compact else "每个给定单元都要原样返回 id/start/end/text；")
        +
        "不得省略任何单元。一个单元可含多个事实主张，逐项列入 claims，保留主语、受事、"
        "时序、否定、知情、动机、转述与推测模态。classification 只能为 factual 或 nonfactual。"
        "若有任何关于既有世界、用户历史或剧情的断言，必须选 factual；情绪、寒暄、"
        "明确无法确认和新创作的当前动作可选 nonfactual。不得把同主题当成支持。"
        "只引用下列准入 evidence 的 domain+id，并遵守 allowed_claim_scopes。每个 claim"
        "须选 claim_scope：world_fact、attributed_knowledge、user_utterance、"
        "user_preference、dialogue_utterance 或 persona_identity。对话中的旧回答或"
        "用户纠正只证明谁说过什么，不自动证明剧情世界真相；persona 只证明设定身份。"
        "inferred Episode 仅供归因线索。truncated 来源仅能证明可见节录。"
        "legacy Episode 是摘要线索，不能凭相同人物自动批准摘要之外的承诺。"
        +
        ("每个 answer_quote 须在所属 unit 内逐字且唯一出现。" if compact
         else "所有主张必须有文本内 answer_start/end 绝对偏移。")
        +
        "answer_quote 必须逐字等于全文对应 offset 的文字。证据不足则 supported=false。"
        "若任何单元不能处理，status=incomplete，不能填 complete。"
        "绝不自行缩小待审主张。只返回 JSON，不要 markdown。\n"
        f"当前用户原话：{question}\n解析后的检索问题（仅作指代消解，不是证据）：{resolved_question}\n"
        f"全文：{draft}\n来源政策与证据（含对话历史）：{json.dumps(snapshot, ensure_ascii=False)}\n"
        f"批次：{batch_id + 1}/{batch_count}\n待审单元：{json.dumps(batch, ensure_ascii=False)}\n"
        f"格式示例：{json.dumps(schema, ensure_ascii=False)}"
    )


def build_legacy_rewrite_prompt(*, question: str, resolved_question: str,
                                draft: str, reason: str,
                                snapshot: dict[str, Any]) -> str:
    return ("只保留以下回答中有当前准入证据支持的内容；缺证部分删除或明确表示无法确认。"
            "保留已支持的核心，不新增动机、知情、原因或排他性。只输出给用户的答复。\n"
            f"当前问题：{question}\n解析问题：{resolved_question or question}\n草稿：{draft}"
            f"\n审查失败：{reason}\n证据及历史：{json.dumps(snapshot, ensure_ascii=False)}")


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
