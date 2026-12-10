"""Collect optional perspective and relationship context for a writer."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any
import asyncio
from dataclasses import dataclass
import re
from time import perf_counter
from packages.protocol.contracts.memory import uses_source_ledger

from services.core.chatbot.call_options import accepts_keyword
from services.core.chatbot.character_life import private_desktop
from services.core.chatbot.reply import require_live_task
from services.core.chatbot.trace.live import emit
from services.core.chatbot.turn import RecalledTurn
from services.core.chatbot.utils.logger import setup_logger

if TYPE_CHECKING:
    from services.core.chatbot.chat_service import ConversationCoordinator


logger = setup_logger(__name__)


@dataclass(slots=True)
class RoleGuidance:
    current: str
    previous: str
    plan: Any
    snapshot: Any
    metadata: dict[str, Any]


def relationship_dialogue_sources(turn: RecalledTurn) -> tuple[str, ...]:
    """Track the actual history and recalled dialogue available to this appraisal."""
    ids = {t.message_id if t.role == "user" else t.reply_to for t in turn.messages}
    raw = turn.memory.raw_result
    for group in ("events", "claims", "history", "clarifications"):
        for row in raw.get(group, ()):
            ids.update(row.get(key) for key in ("id", "source_id", "anchor_id", "question_id", "reply_id"))
            ids.update(row.get("support_ids", ()))
    ids.add(raw.get("current_address", {}).get("source_id"))
    return tuple(sorted(value for value in ids if isinstance(value, str) and re.fullmatch("[a-f0-9]{32}", value)))


async def plan_reaction(host: ConversationCoordinator, turn: RecalledTurn) -> RoleGuidance:
    identity, web_evidence, turn_needs = turn.request.identity, turn.request.web, turn.request.needs
    messages, memory = turn.messages[-20:], turn.memory
    social_addendum = ""
    role_state_addendum = ""
    social_plan = None
    role_snapshot = None
    social_started = perf_counter()
    social_metadata: dict[str, Any] = {"status": "disabled"}
    if host.social_reasoner is not None and web_evidence is None:
        try:
            persona = host.persona_prompt_factory() if host.persona_prompt_factory is not None else ""
            state_options = {}
            if identity.platform == "desktop" and accepts_keyword(host.social_reasoner.plan, "present_avatar"):
                state_options["present_avatar"] = True
            if host.role_state_store is not None:
                if (private_desktop(identity, turn.request.session_key)
                        and uses_source_ledger(host.memory_system)
                        and hasattr(host.memory_system, "has_withdrawn_sources")):
                    host.role_state_store.reconcile_legacy(identity, lambda:
                        host.memory_system.has_withdrawn_sources(identity, turn.request.session_key))
                role_snapshot = host.role_state_store.read(identity, persona)
                previous_role_state = role_snapshot.to_prompt()
                if previous_role_state is not None:
                    role_state_addendum = role_snapshot.prompt_addendum()
                if accepts_keyword(host.social_reasoner.plan, "previous_role_state"):
                    state_options["previous_role_state"] = previous_role_state
            if turn_needs is not None and not turn_needs.social_plan:
                social_metadata = {"status": "not_needed"}
            else:
                async with asyncio.timeout(12.0 if turn_needs is not None else None):
                    social_plan = await host.social_reasoner.plan(
                        messages=messages, memory=memory,
                        persona=host.speaking_persona_factory() if host.speaking_persona_factory else persona,
                        **state_options,
                    )
                require_live_task()
                social_addendum = social_plan.prompt_addendum().strip()
                social_metadata = social_plan.metadata()

        except TimeoutError:
            social_metadata = {"status": "timeout"}
        except Exception as exc:
            # Planning is optional: malformed plans never replace the
            # regular writer or persist guesses about the user's beliefs.
            social_metadata = {"status": "unavailable", "error_type": type(exc).__name__}
            logger.warning("Social planning unavailable: %s", type(exc).__name__)
        emit("route", "角色狀態與本輪互動規劃", data=social_metadata)
    turn.timings["social_reasoning_seconds"] = round(perf_counter() - social_started, 6)
    return RoleGuidance(social_addendum, role_state_addendum, social_plan, role_snapshot, social_metadata)
