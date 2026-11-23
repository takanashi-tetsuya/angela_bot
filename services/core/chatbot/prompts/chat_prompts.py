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
    CHAT_SYSTEM_TEMPLATE.format(memory_context="本輪未觸發長期記憶檢索。")
    + "\n\n"
    + render_persona_prompt(name="助理", description="對話助理", style="自然、清楚",)
)

PRIVATE_MEMORY_EMERGENCY_REPLY = system_prompt_value("chat", "private_memory_emergency_reply")
CREATIVE_ROUTE_ADDENDUM = system_prompt_value("chat", "creative_route_addendum")
LIGHT_ROUTE_ADDENDUM = system_prompt_value("chat", "light_route_addendum")
CREATIVE_DETAIL_ADDENDUM = system_prompt_value("chat", "creative_detail_addendum")
CACHED_RECALL_ADDENDUM = system_prompt_value("chat", "cached_recall_addendum")
UNRESOLVED_RECALL_ADDENDUM = system_prompt_value("chat", "unresolved_recall_addendum")
FINAL_PERSONA_ADDENDUM = system_prompt_value("chat", "final_persona_addendum")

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
        memory_context=memory_context or "本輪未觸發長期記憶檢索。",
    )
    if (
        "当前用户的私人记忆" in memory_context
        and "没有找到可支持回答的 Episode" in memory_context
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
    return f"近期对话：\n{history}\n\n当前用户输入：{current_text}"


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
        "【当前角色扮演记忆视图】",
        "共享剧情只提供人物/地点/概念风格，不代表历史事件正在此刻再次发生。",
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
    lines.append("\n【当前用户/公共记忆】")
    lines.extend(current_rows or ["无可靠命中。"])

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
                    (name, f"{name}：{description}" if description else name)
                )
    focus = focus_text.casefold()
    focused_rows = [
        rendered
        for name, rendered in concept_rows
        if name.casefold() in focus
        or (len(name) >= 2 and name[-2:].casefold() in focus)
        or (len(name) >= 2 and name[:2].casefold() in focus)
    ]
    lines.append("\n【剧情 Concept 风格参考】")
    lines.extend(
        (focused_rows or [row for _name, row in concept_rows[:6]])
        or ["无可靠命中；只做保守的日常创造。"]
    )
    lines.append("\n不得把未展示的历史 Episode 细节声称为刚发生的任务、消息或系统记录。")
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
        "以下是當前用戶先前對話的整理。可依用戶親口分享的內容回想他曾怎麼說；"
        "舊助理回覆不是用戶經歷，對話摘要也不能證明第三方事件客觀發生。"
        if private else
        "以下是與問題相關的記憶摘要。它們是尋找原文的線索；轉述、推測與聯想不能寫成確定事實。"
    )]
    if episodes:
        lines.append("\n【先前對話摘要】" if private else "\n【相關劇情摘要】")
        for item in episodes:
            story_time = _compact_prompt_text(item.get("story_time_text", ""), 160)
            text = _compact_prompt_text(item.get("text", ""), 1_200)
            origin = _compact_prompt_text(item.get("evidence_origin", "unknown"), 32)
            status = _compact_prompt_text(item.get("epistemic_status", "unknown"), 32)
            generation = item.get("generation", 0)
            note = _compact_prompt_text(item.get("epistemic_note", ""), 240)
            if private and origin == "system":
                label = "舊助理說法，不代表用戶親口確認"
            elif private and origin == "mixed":
                label = "對話整理，請區分用戶原話與舊助理回覆"
            elif origin == "importer":
                label = (
                    "導入者提供，非用戶親口自述" if private
                    else "導入者補充，不能當成原作原文"
                )
            elif status == "reported":
                label = "私人來源中的轉述" if private else "角色或文件中的轉述"
            elif status == "speculative":
                label = "尚未證實的推測"
            elif origin == "source" and generation == 0:
                label = ""
            else:
                label = "來源未明的私人整理" if private else "待核對的間接記憶"
            when = f"；{'時間' if private else '故事時間'}：{story_time}" if story_time else ""
            caveat = f"；限定：{note}" if note and not (private and origin == "mixed") else ""
            prefix = f"{label}：" if label else ""
            lines.append(f"{prefix}{text}{when}{caveat}")
    else:
        lines.append(
            "\n【先前對話摘要】目前沒有可靠命中。" if private
            else "\n【相關劇情摘要】目前沒有可靠命中。"
        )

    if concepts:
        lines.append("\n【私人記憶線索】" if private else "\n【相關概念】")
        for item in concepts:
            lines.append(
                f"{_compact_prompt_text(item.get('canonical_name', ''), 120)}："
                f"{_compact_prompt_text(item.get('description', ''), 420)}"
            )

    if chronology:
        lines.append("\n【时间线备注】")
        lines.extend(
            _compact_prompt_text(item, 500) for item in chronology[:12]
        )

    if fact_contract.get("requires_uncertainty"):
        lines.append(
            "\n【證據仍不完整】部分問題尚無直接支持；回答時請明確保留不確定性。"
        )

    lines.append(
        "\n若用戶問自己先前說過什麼，就按其自述回答，避免把『記得他如此說』誤寫成"
        "『已獨立證明事情確曾發生』。日常陪伴可自然使用相關偏好，不需報告檢索過程。"
        if private else
        "\n回答時保留原文的說話者、時間、否定與不確定語氣。間接記憶只可作線索；"
        "缺少直接依據就明確說無法確認。"
    )
    rendered = "\n".join(lines)
    if len(rendered) <= max_chars:
        return rendered
    suffix = "\n[长期记忆上下文因长度限制已截断]"
    return rendered[: max_chars - len(suffix)].rstrip() + suffix


def render_domain_memory_section(domain: str, context: str) -> str:
    titles = {
        "user": "当前用户的私人记忆",
        "public": "所有用户共享的公共记忆",
        "knowledge": "外部剧情知识库",
    }
    if context:
        return f"===== {titles[domain]} =====\n{context}"
    if domain == "user":
        return (
            "===== 当前用户的私人记忆 =====\n"
            "本轮已检索当前用户的私人记忆，但没有找到可支持回答的 Episode。"
            "不得声称记得具体暗号、偏好、约定或共同经历，也不得用其他用户的内容补全。"
        )
    if domain == "knowledge":
        return (
            "===== 外部剧情知识库 =====\n"
            "本轮已检索剧情知识库，但没有找到可支持回答的 Episode。"
            "应说明证据不足，不得仅凭角色常识猜测剧情事实。"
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
        "\n\n【這輪私人記憶的使用方式】",
        "以下提醒只約束事實，不限制角色語氣和自然表達。",
        "证据只是允许边界，不是必答清单；同主题命中不等于已找到所问关系、事件或时间。",
    ]
    if state == "missing":
        lines.append(
            "当前没有可靠私人证据：不得提出任何具体答案候选或虚构过去经历，"
            "请自然承认想不起来或不确定。"
        )
        if has_non_private_evidence:
            lines.append(
                "这只表示当前用户的私人经历没有命中，不等于剧情知识缺失。"
                "公共/剧情证据直接支持的作品事实可以正常回答，但不得把它说成使用者亲口提供的私人记忆。"
            )
    else:
        lines.append(
            "直接記錄且正文明確為使用者所說的內容，可以自然寫成"
            "‘使用者親口告訴我’。推測或轉述不得升級為使用者親口事實。"
        )
        has_importer = any(item.get("origin") == "importer" for item in evidence)
        if has_importer and "导入者" in question:
            lines.append(
                "使用者本輪明確要求區分來源：涉及導入者補充內容時必須直接使用"
                "‘导入者’一词，并把它说明为推测；不能改称‘系统记录’或‘某个猜测’。"
            )
        elif has_importer:
            lines.append(
                "存在導入者推測，但若它不是回答所必需，可以完全不提；若提及，"
                "必须明确称为‘导入者的推测’。"
            )
    if not private_retrieval_sufficient:
        lines.append(
            "私人检索未覆盖问题所需事实；旧问题、旧回答或同主题记录不能当作答案。"
            "不要猜测记不起的原因，也不要提出可能答案。"
        )
    if has_non_private_evidence and not knowledge_retrieval_sufficient:
        lines.append(
            "剧情检索也未完整覆盖所问事实：不要用无关人物资料补答案；可自然说记不清或无法确认。"
        )
    return "\n".join(lines)


def private_memory_contract_policy(
    *, has_importer: bool
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    required = [
        "优先采用 source+observed/asserted 的直接证据",
        "reported/speculative/importer/system 内容必须保留归因和不确定性",
    ]
    if has_importer:
        required.append(
            "若回答涉及 origin=importer 的内容，必须明确说‘导入者’，不得模糊称为系统记录或某个推测"
        )
    forbidden = (
        "添加证据中不存在的用户偏好、暗号或共同经历",
        "把推测、转述或系统生成内容说成用户亲口确认",
        "把一个用户的私人事实写成另一个用户的记忆",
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
        "只审计回答实际断言的两类过去事实：①当前用户的偏好、约定、共同经历；②作品设定和剧情。"
        "例：‘我记不清X’没有 claims；‘可能因为Y’仍断言了候选原因Y，必须审计。"
        "‘我不记得X，但我知道A属于B’必须把A属于B列为 lore_claim。"
        "当前动作、情绪、请求和未来承诺也不列入 claims。不要把用户问题抄成 claim。\n"
        "私人事实只能使用 contract.evidence；reported/speculative/importer/system 必须保留归因。"
        "state=missing 时不得猜具体过去事实，但明确说不记得、请求用户重述可以通过。\n"
        "剧情事实只能使用 non_private_evidence。把复合句拆成原子 lore_claims，每项必须列直接支持ID；"
        "只有同一人物但未支持该关系、事件、原因或时间，不算证据。任一项无ID则 violations 非空且"
        "passed=false。回答可以只表达不确定；没有剧情主张时 lore_claims=[] 且 passed=true。"
        "绝不能因为回答没有解决用户问题而判违规。"
        "提及 origin=importer 时必须称为‘导入者的推测’。\n"
        f"事实契约：{json.dumps(contract, ensure_ascii=False)}\n"
        f"用户当前问题：{question}\n"
        f"待审计回答：{draft}\n"
        "各类主张最多8项，违规最多3项，reason不超过60字。只输出JSON："
        f"{json.dumps(schema, ensure_ascii=False)}"
    )


def private_memory_rewrite_instruction(
    *, contract: dict[str, Any], draft: str, violations: list[Any]
) -> str:
    return (
        "\n\n【长期记忆回答重写任务】\n"
        "上一版回答存在事实边界问题。保留当前角色人格、与用户的情绪关系和自然表达，但删除所有未获"
        "事实契约支持的私人记忆主张和作品/剧情主张。只有 non_private_evidence 直接支持的剧情事实"
        "才可保留；没有命中问题所需关系或事件时，自然说明目前找不到可靠依据。不要解释审计、数据库"
        "或重写过程；只输出给用户看的新回复。不要"
        "照抄固定道歉模板，可以自由改变动作、节奏和措辞。\n"
        "事实契约的 evidence 不是必答清单：只回答用户实际询问的部分即可；除非问题要求区分来源，否则"
        "可以完全省略没有用于回答的 importer/speculative 内容。\n"
        "若 private_retrieval_sufficient 与 knowledge_retrieval_sufficient 都为 false，"
        "只用自然的现在时表达无法可靠回忆或确认，并邀请使用者补充；不要猜测遗忘原因，"
        "不要复述无关人物资料，也不要提出可能答案。措辞与动作可自由发挥。\n"
        f"事实契约：{json.dumps(contract, ensure_ascii=False)}\n"
        f"上一版回答：{draft}\n"
        f"发现的问题：{json.dumps(violations, ensure_ascii=False)}"
    )


def knowledge_consolidation_query(rows: list[dict[str, Any]]) -> str:
    lines = ["回答後請核對以下可能的劇情關聯。它們只是待驗證的線索，不能當作證據。",
             "請重新查找原始劇情；只有原文支持時才建立可重用聯想。"
             "本輪任務、訊息與使用者互動不屬於原作事實。"]
    for row in rows:
        claim = str(row.get("candidate_inference") or "").strip()
        if claim:
            lines.append(f"待核對的關聯：{claim}")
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
        label = "劇情來源摘要" if row.get("evidence_origin") == "source" else "間接記憶摘要"
        status = str(row.get("epistemic_status") or "unknown")
        if status == "speculative":
            label += "，屬推測"
        elif status == "reported":
            label += "，屬轉述"
        episode_lines.append(f"第 {episode_id} 條{label}：{claim}")
    route_note = "當前回答屬新互動創作。" if route.get("creative") else "當前回答涉及劇情或既有記憶。"
    return (
        "請閱讀這次對話，判斷回答中是否真的產生了值得長期保存的新內容。"
        "你不需要改寫回答。當前對話中新發生的互動只能作私人記憶；"
        "關於原作的穩定推論，必須由下面兩條不同的劇情摘要共同支持，"
        "不能從題目、助理回答或作品常識補造。轉述與推測要保留原有限定。"
        "普通共現、單條摘要的重述與缺證猜測都不寫入。\n\n"
        f"使用情境：{route_note}\n"
        f"使用者問：{question}\n"
        f"助理回答：{assistant_response}\n\n"
        f"本輪可見的劇情摘要：\n{chr(10).join(episode_lines) or '沒有。'}\n\n"
        "請分別列出可跨使用者重用的劇情推論、只屬於本輪互動的私人候選，"
        "以及應捨棄的內容；每類最多三項。劇情推論要指出兩條依據的編號、"
        "推論種類、把握程度及一句話理由。請將三類結果分別放在 "
        "knowledge_candidates、private_candidates、rejected_claims 中。"
    )


__all__ = (
    "CREATIVE_DETAIL_ADDENDUM",
    "CACHED_RECALL_ADDENDUM",
    "CREATIVE_ROUTE_ADDENDUM",
    "FINAL_PERSONA_ADDENDUM",
    "INLINE_MEMORY_PROMPT",
    "LIGHT_ROUTE_ADDENDUM",
    "MEMORY_CONSOLIDATION_SYSTEM",
    "PERSONA_FALLBACK_SYSTEM",
    "CHAT_SYSTEM_TEMPLATE",
    "PRIVATE_MEMORY_EMERGENCY_REPLY",
    "PRIVATE_MEMORY_AUDIT_SYSTEM",
    "PRIVATE_MEMORY_MISSING_ADDENDUM",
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
