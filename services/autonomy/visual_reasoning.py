"""Transient decisions about a granted screen. Only enumerated goals reach the renderer."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from services.perception.world import APPEARANCES, KINDS


class VisualDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    intention: Literal["inspect", "look_again", "ask", "give_space"]
    subject: int = Field(ge=0, le=3)
    hold_seconds: int = Field(ge=5, le=60)


class VisualReasoning:
    def __init__(self, screen, clock, recall=None):
        self.screen, self.clock = screen, clock
        self.recall = recall
        self.accepted = 0
        self.reset()

    def reset(self):
        self.signature = None
        self.intention = self.target = None
        self.until = 0.
        self.last_review = None
        self.review_outcome = None

    def subjects(self):
        world = self.screen.exploration.world
        eligible = (obj for obj in world.objects.values() if obj.kind in KINDS and obj.confidence >= .68
                    and obj.appearance in APPEARANCES and self.clock() - obj.last_seen < 90)
        return sorted(eligible, key=lambda obj: (-obj.confidence, obj.first_seen, obj.id))[:4]

    def new_evidence(self):
        if self.screen.state != "active" or not callable(getattr(self.screen.vision, "choose_focus", None)):
            return False
        subjects = self.subjects()
        signature = frozenset((o.id, o.kind, o.appearance, o.edits >= 2) for o in subjects)
        changed = signature != self.signature
        self.signature = signature
        return bool(signature) and changed

    def current(self):
        if self.screen.state != "active" or self.clock() >= self.until:
            return None
        obj = self.screen.exploration.world.objects.get(self.target)
        return self.intention if obj and obj.confidence >= .68 else None

    async def deliberate(self, context):
        screen = self.screen
        model, epoch = screen.vision, screen.generation
        subjects = self.subjects()
        if screen.state != "active" or not subjects or model is None or screen.inspection_pending:
            return
        focus = screen.exploration.target
        options = [dict(kind=obj.kind, appearance=obj.appearance, confidence=round(obj.confidence, 2),
                        focused=obj.id == focus, inspected=obj.observed_at is not None,
                        changing=obj.edits >= 2, asked=obj.asked) for obj in subjects]
        situation = dict(options=options, emotion=context.get("emotion", "neutral"),
                         goal=context.get("local_goal", "survey"), previous_intention=self.current(),
                         previous_review=self.review_outcome)
        memory = self.recall() if self.recall else None
        if memory:
            situation["previous_observation"] = dict(kind=memory.kind, changed=bool(memory.changes),
                                                      minutes_ago=int(max(0, self.clock()-memory.observed_at)//60))
        raw = await model.choose_focus(situation)
        decision = VisualDecision.model_validate(raw)
        if decision.subject >= len(subjects):
            raise ValueError("Selected subject is unavailable")
        subject = subjects[decision.subject]
        if (screen.state != "active" or screen.generation != epoch or screen.vision is not model
                or screen.inspection_pending or screen.exploration.world.objects.get(subject.id) is not subject
                or subject.confidence < .68 or subject.appearance != options[decision.subject]["appearance"]):
            return
        self.intention, self.target = decision.intention, subject.id
        self.accepted += 1
        self.until = self.clock() + decision.hold_seconds
        if decision.intention == "look_again" and self.last_review != self.signature:
            self.last_review = self.signature
            result = await screen.inspect_now()
            if screen.generation == epoch and self.current() == "look_again":
                if result.state == "confirmed":
                    self.review_outcome = "corroborated" if any(o.kind == subject.kind for o in result.objects) else "changed"
                    self.intention = "inspect" if self.review_outcome == "corroborated" else "give_space"
                else:
                    self.review_outcome, self.intention = "inconclusive", "give_space"
        return decision.intention
