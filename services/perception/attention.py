"""Choose observations worth investigating and plan interruptible, receipt-driven movement."""
from math import dist
from dataclasses import dataclass
from .world import center

SKILLS = ("observe", "approach", "turn_toward", "turn_back_to_camera", "crouch_and_examine",
          "point_at", "lean_forward", "return_to_idle")
SEMANTIC_VALUE = {"chart":.84, "code_editor":.74, "image":.60, "document":.48, "panel":.24}

@dataclass(frozen=True)
class AttentionTraits:
    curiosity: float = .6
    focus_seconds: float = 5.

    @classmethod
    def from_profile(cls, profile):
        values = profile.get("desktop_attention", {})
        return cls(curiosity=max(0., min(1., float(values.get("curiosity", .6)))),
                   focus_seconds=max(2., min(20., float(values.get("focus_seconds", 5)))))

class VisualAttentionController:
    def __init__(self, traits=None):
        self.traits = traits or AttentionTraits()
        self.selected = None
        self.since = 0.
        self.scores = {}

    def select(self, world, now, *, emotion, goal, busy=False, origin=(.5,.7), topic=None, preferred=None):
        if busy:
            return None
        self.scores.clear()
        for obj in world.objects.values():
            if now < obj.retry_at:
                continue
            if obj.explored_at is not None and (obj.changed_at <= obj.explored_at or now-obj.explored_at < 40):
                continue
            score = SEMANTIC_VALUE[obj.kind] * obj.confidence
            score += max(0., (.14 + .20 * self.traits.curiosity) * (1 - (now - obj.changed_at)/90))
            score += {"curious":.18, "surprised":.08, "sad":-.14, "relaxed":-.10}.get(emotion, 0.)
            score += .12 if goal == "survey" else -.12 if goal == "unwind" else 0
            if obj.kind == topic:
                score += .20
            if obj.id == preferred:
                score += .42
            score -= .20 * dist(center(obj.bounds), origin)
            if obj.id == self.selected:
                score += .17
            self.scores[obj.id] = score
        if self.selected in self.scores and now-self.since < self.traits.focus_seconds:
            return world.objects[self.selected]
        winner = max(self.scores, key=self.scores.get, default=None)
        if winner and self.scores[winner] < .45:
            winner = None
        if winner != self.selected:
            self.since = now
            self.selected = winner
        return world.objects.get(winner)


def examination(obj, skills, display, *, origin=(.5,.7), emotion="curious", topic=None):
    """Choose how to inspect this object. The renderer verifies each chosen step."""
    if not display or not obj.localized:
        return [s for s in ("observe", "return_to_idle") if s in skills]
    where = center(obj.bounds)
    distance = dist(where, origin)
    working_editor = obj.kind == "code_editor" and obj.edits >= 2
    cautious = working_editor or emotion in {"sad","angry","relaxed"} or obj.kind == "panel"
    close_look = not cautious and (obj.kind in {"chart","code_editor","document"} or obj.kind == topic)
    approaching = close_look and distance > .14 and "approach" in skills
    phases = ["observe"]
    if approaching:
        phases.append("approach")
    if distance > .12 or close_look:
        phases.append("turn_toward")
    if obj.kind == "chart" and obj.kind == topic and "point_at" in skills:
        phases.append("point_at")
    elif close_look and (approaching or distance <= .14):
        if where[1] >= .52 and "crouch_and_examine" in skills:
            phases.append("crouch_and_examine")
        elif where[1] >= .24 and "lean_forward" in skills:
            phases.append("lean_forward")
    elif not cautious and obj.kind == "chart" and "point_at" in skills:
        phases.append("point_at")
    phases.extend(["turn_back_to_camera", "return_to_idle"])
    return [p for p in phases if p in skills]


def question(obj, now):
    if obj.asked or obj.confidence < .68:
        return None
    observed = obj.observed_at is not None and obj.observed_at >= obj.changed_at
    corroborated = obj.confidence >= .82 or obj.sightings >= 2
    if obj.kind == "chart" and (observed and corroborated or
                                (obj.sightings >= 2 and now-obj.changed_at >= 6) or
                                (obj.confidence >= .82 and now-obj.changed_at >= 12)):
        return "visual_chart"
    if obj.kind == "code_editor":
        if obj.edits and now-obj.edited_at < 5:
            return None
        if now-obj.first_seen >= 180 and obj.edits >= 2:
            return "visual_code"
    # A completed look is evidence of the character's attention, even when an
    # uncertain bounding box rules out walking. It says nothing about what the
    # user is doing in an editor or about the contents of a document or image.
    if observed and corroborated:
        return {"code_editor": "visual_editor", "document": "visual_document", "image": "visual_image"}.get(obj.kind)
    return None
