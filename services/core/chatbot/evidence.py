"""Select bounded replies and check how the writer used retrieved graph evidence."""
from __future__ import annotations

import re

from services.core.chatbot.final_answer_gate import GENERATION_FAILURE_REPLY
from services.core.chatbot.reply_notices import GENERATION_TIMEOUT_REPLY
from services.core.chatbot.llm.codex_cli import CodexTimeout
from services.core.chatbot.llm.engine import ModelRequestTimeout
from packages.protocol.contracts.memory import MemoryRoute, RetrievedMemory


_BRIDGE_OBSERVATION_RE = re.compile(
    r"槽[“\"](?P<slot>.*?)[”\"].*?其观察为：(?P<observation>.*?)(?=；槽|；此边|$)",
    re.DOTALL,
)
_CAUSAL_ASSERTION_RE = re.compile(
    r"导致|造成|促成|引发|使得|源于|因此|所以"
)
_NEGATED_CAUSAL_PREFIX_RE = re.compile(
    r"(?:并未|尚未|未曾|未必|没有|并非|不会|不能|无法|不足以|不一定|不可能|不|未)"
    r"\s*(?:直接|必然|真正|实际|可能|一定)?\s*$"
    r"|(?:不能说明|无法证明|不足以说明|没有证据表明|并不能证明)[^，。；！？!?]{0,16}$"
)


def all_recalled_domains_cached(
    memory: RetrievedMemory, route: MemoryRoute
) -> bool:
    domains = memory.raw_result.get("domains", {})
    if not isinstance(domains, dict):
        return False
    required = [
        name
        for name, enabled in (
            ("user", route.user),
            ("public", route.public),
            ("knowledge", route.knowledge),
        )
        if enabled
    ]
    return bool(required) and all(
        isinstance(domains.get(name), dict)
        and (
            bool(domains[name].get("service_cache_hit"))
            or (
                (domains[name].get("rerank_trace") or {}).get(
                    "cache_kind"
                )
                == "audited_association_cue"
            )
        )
        for name in required
    )


def all_recalled_domains_unresolved(
    memory: RetrievedMemory, route: MemoryRoute
) -> bool:
    domains = memory.raw_result.get("domains", {})
    if not isinstance(domains, dict):
        return False
    required = [
        name
        for name, enabled in (
            ("user", route.user),
            ("public", route.public),
            ("knowledge", route.knowledge),
        )
        if enabled
    ]
    if not required:
        return False
    for name in required:
        value = domains.get(name)
        if not isinstance(value, dict):
            return False
        if value.get("empty_domain"):
            continue
        audit = value.get("memory_evidence_audit")
        if isinstance(audit, dict) and audit.get("status") == "reviewed":
            if any(
                isinstance(slot, dict) and slot.get("status") != "supported"
                for slot in audit.get("slots", [])
            ):
                continue
        selector = ((value.get("evidence_slot_trace") or {}).get("slot_selector_v2") or {})
        if selector.get("masked_missing_slots"):
            continue
        quality = value.get("retrieval_quality")
        if not isinstance(quality, dict):
            return False
        if quality.get("sufficient") is True:
            return False
    return True


def association_capsule_reply(memory: RetrievedMemory) -> str:
    """Render a dynamic, audited cached relation when the gateway is down."""

    domains = memory.raw_result.get("domains", {})
    if not isinstance(domains, dict):
        return ""
    for value in domains.values():
        if not isinstance(value, dict):
            continue
        rerank = value.get("rerank_trace") or {}
        if rerank.get("cache_kind") != "audited_association_cue":
            continue
        for capsule in rerank.get("association_capsules") or []:
            relation = str(capsule.get("relation_text") or "").strip()
            if relation:
                if str(capsule.get("relation_key") or "").casefold() == (
                    "evidence_bridge"
                ):
                    observations: list[str] = []
                    for match in _BRIDGE_OBSERVATION_RE.finditer(relation):
                        slot_chars = {
                            char
                            for char in match.group("slot")
                            if char.isalnum() or "\u3400" <= char <= "\u9fff"
                        }
                        sentences = [
                            value.strip("；。 ")
                            for value in re.split(
                                r"[。！？!?]", match.group("observation")
                            )
                            if value.strip("；。 ")
                        ]
                        if not sentences:
                            continue
                        best = max(
                            sentences,
                            key=lambda value: (
                                len(slot_chars.intersection(set(value))),
                                -sentences.index(value),
                            ),
                        )
                        observations.append(best[:180])
                    if len(observations) >= 2:
                        return (
                            f"老师，我能确认两件事：{observations[0]}；另外，"
                            f"{observations[1]}。两者可以一起参考，但现有证据"
                            "不足以直接判为因果。"
                        )
                    facts = relation.removeprefix("查询综合推论：").strip()
                    for marker in (
                        "；此关联只用于",
                        "；该关联只用于",
                        "；只用于",
                    ):
                        facts = facts.split(marker, 1)[0].strip()
                    facts = facts.replace("一段证据记录", "", 1)
                    facts = facts.replace("，另一段记录", "；", 1)
                    facts = facts.strip("；。 ")
                    if facts:
                        return (
                            f"老师，我记得相关的两件事：{facts}。"
                            "它们可以一起作为线索，但现有证据不足以把二者直接判为因果。"
                        )
                return f"老师，我记得这两件事是这样连起来的：{relation[:500]}"
    return ""


def generation_failure_reply(error: Exception) -> str:
    """Select the local failure reply without promoting graph summaries to evidence."""
    if isinstance(error, (CodexTimeout, ModelRequestTimeout)):
        return GENERATION_TIMEOUT_REPLY
    return GENERATION_FAILURE_REPLY


def evidence_bridge_boundary_violation(
    reply: str,
    memory: RetrievedMemory,
) -> bool:
    """Reject positive causal upgrades of a retrieval-only bridge."""

    domains = memory.raw_result.get("domains", {})
    if not isinstance(domains, dict):
        return False
    has_bridge = False
    for value in domains.values():
        if not isinstance(value, dict):
            continue
        rerank = value.get("rerank_trace") or {}
        if rerank.get("cache_kind") != "audited_association_cue":
            continue
        has_bridge = any(
            str(item.get("relation_key") or "").casefold()
            == "evidence_bridge"
            for item in list(rerank.get("association_capsules") or [])
            if isinstance(item, dict)
        )
        if has_bridge:
            break
    if not has_bridge:
        return False
    for match in _CAUSAL_ASSERTION_RE.finditer(reply):
        prefix = reply[max(0, match.start() - 24) : match.start()]
        # A negation must qualify the causal predicate. A character such
        # as 未 inside the actor name 未花 is not a negative statement.
        if _NEGATED_CAUSAL_PREFIX_RE.search(prefix):
            continue
        return True
    return False
