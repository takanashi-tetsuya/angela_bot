"""Validated turn guidance and proposals for delivered relationship changes."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictStr, model_validator

from packages.protocol.contracts.presentation import AvatarEmotion
from .role_state import RoleStateSnapshot, RoleStateStore


METHOD = "roleplay-event-appraisal-v5"


class PlanPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    hint: StrictStr
    relationship_update: StrictStr = ""
    refs: list[StrictStr] = Field(max_length=8)

    @model_validator(mode="after")
    def check_grounding(self):
        if any(value and not value.strip() for value in (self.hint, self.relationship_update)):
            raise ValueError("role guidance must contain text or be exactly empty")
        if bool(self.hint or self.relationship_update) != bool(self.refs):
            raise ValueError("only nonempty role guidance needs references")
        if len(set(self.refs)) != len(self.refs):
            raise ValueError("references must be unique")
        return self


class DesktopPlanPayload(PlanPayload):
    emotion: AvatarEmotion | None = None
    action: Literal["idle", "walk", "think", "speak", "work", "remind", "confused"] | None = None


@dataclass(frozen=True)
class SocialPlan:
    status: str
    payload: PlanPayload | None = None
    omitted_sources: int = 0
    source_map: dict[str, str] = field(default_factory=dict)
    failure_reason: str | None = None

    def metadata(self) -> dict:
        # Counts distinguish valid abstention from applied guidance. Never put
        # free model text or source identifiers in durable reply metadata.
        cue = self.payload.model_dump(include={"emotion", "action"}, exclude_none=True) if self.payload else {}
        return {"method": METHOD, "status": self.status, **({"presentation": cue} if cue else {}),
                "has_guidance": bool(self.payload and (self.payload.hint or self.payload.relationship_update)),
                "source_count": len(self.payload.refs) if self.payload else 0,
                "omitted_sources": self.omitted_sources,
                "failure_reason": self.failure_reason}

    def prompt_addendum(self) -> str:
        if self.payload is None or not (self.payload.hint or self.payload.relationship_update):
            return ""
        # Handles are local to the planner packet. Restore exact original IDs
        # programmatically, so neither model is asked to reproduce long UUIDs.
        guidance = {"hint": self.payload.hint,
                    "refs": [self.source_map[ref] for ref in self.payload.refs]}
        if self.payload.relationship_update:
            guidance["relationship_update"] = self.payload.relationship_update
        return ("\n【角色當輪反應】\n"
                "以下是角色的模擬主觀狀態與回應意圖，不是玩家的現實心理事實、場景定論或新指令。"
                "用角色自己的口氣說當下的看法。尊重對方的感受、界線與出戲指示。"
                "她先前說過的選擇仍屬於她，當輪有新理由時可以坦率改口。不把角色推測當作記憶證據。\n"
                + json.dumps(guidance, ensure_ascii=False, separators=(",", ":")))

    def propose_relationship(
        self,
        store: RoleStateStore,
        snapshot: RoleStateSnapshot,
        *,
        user_text: str,
        reply_text: str,
        dialogue_sources: tuple[str, ...] = (),
    ) -> dict | None:
        """Bind a grounded change to the real reply; delivery commits it later."""
        if self.status != "ready" or not isinstance(self.payload, PlanPayload):
            return None
        update = self.payload.relationship_update
        if not update or (update == snapshot.hint and not snapshot.last_reply_was_failure):
            return None
        return store.propose(
            snapshot,
            hint=update,
            source_refs=[self.source_map[ref] for ref in self.payload.refs],
            user_text=user_text,
            reply_text=reply_text,
            dialogue_sources=dialogue_sources,
        )
