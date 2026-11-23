"""Optional character appraisal and delivery-bound relationship state."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import os
from pathlib import Path

from .contracts import PlannerEngine, PlannerMessage
from .plan import PlanPayload, SocialPlan
from .planner import SocialReasoner
from .role_state import RoleStateSnapshot, RoleStateStore


__all__ = [
    "PlanPayload",
    "PsychologyPlugin",
    "RoleStateSnapshot",
    "RoleStateStore",
    "SocialPlan",
    "SocialReasoner",
    "create_psychology_plugin",
    "social_reasoning_enabled",
]


@dataclass(frozen=True, slots=True)
class PsychologyPlugin:
    reasoner: SocialReasoner
    store: RoleStateStore

    def close(self) -> None:
        self.store.close()


def social_reasoning_enabled() -> bool:
    value = os.getenv("AEVNEMA_SOCIAL_REASONING", "true").strip().casefold()
    if value in {"true", "1", "yes", "on"}:
        return True
    if value in {"false", "0", "no", "off"}:
        return False
    raise ValueError("AEVNEMA_SOCIAL_REASONING must be a boolean")


def create_psychology_plugin(
    engine: PlannerEngine,
    *,
    state_path: str | Path,
    is_failure_notice: Callable[[str], bool],
    message_factory=PlannerMessage,
) -> PsychologyPlugin | None:
    """Use the engine supplied by the host and open its private state database."""
    if not social_reasoning_enabled():
        return None
    reasoner = SocialReasoner(engine, message_factory=message_factory)
    return PsychologyPlugin(reasoner, RoleStateStore(state_path, is_failure_notice=is_failure_notice))
