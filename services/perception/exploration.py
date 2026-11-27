"""One visual intention at a time, advanced only by receipts from the actual avatar."""
from dataclasses import dataclass
from math import dist
from uuid import uuid4

from .attention import VisualAttentionController, examination, question
from .world import DesktopWorld, center

# Renderer detail is an extensible string on the wire. Persist only known
# presentation outcomes so unexpected client text never enters the event log.
RECEIPT_DETAILS = {
    "already_near", "already_near_box", "already_near_point", "box_kept_clear", "bridge_timeout",
    "busy", "compositor_confirmed", "desktop_constraint", "display_unmapped", "duration_elapsed",
    "focus_kept_clear", "invalid_request", "pose_busy", "pose_timeout", "preempted", "target_required",
    "unsupported_action", "user_interaction",
}

@dataclass(frozen=True)
class VisualQuestion:
    intent: str
    target_id: str


class Exploration:
    def __init__(self, clock, publish, record, *, id_factory=lambda: uuid4().hex):
        self.clock, self.publish, self.record = clock, publish, record
        self.id_factory = id_factory
        self.world = DesktopWorld(id_factory)
        self.attention = VisualAttentionController()
        self.skills = set()
        self.target = None
        self.phases = []
        self.active = None
        self.started = False
        self.deadline = 0.
        self.until = 0.
        self.destination = None
        self.recent_question = {}
        self.origin = (.5, .7)
        self.emotion = "neutral"
        self.discussed = None
        self.discussed_until = 0.

    def conversation(self, text):
        """Keep a short categorical link to an explicit topic, without retaining dialogue."""
        for kind, terms in {"chart":("グラフ","図表","圖表","图表","chart","graph"),
                            "code_editor":("コード","程式","代碼","代码","code","debug"),
                            "document":("文書","ドキュメント","文件","文檔","文档","document"),
                            "image":("画像","写真","圖片","图片","照片","image","photo")}.items():
            if any(term in text.casefold() for term in terms):
                self.discussed, self.discussed_until = kind, self.clock()+900
                for obj in self.world.objects.values():
                    if obj.kind == kind:
                        obj.asked = True
                break

    def clear(self):
        self.world.clear()
        self.target = None
        self.phases.clear()
        self.destination = None
        self.attention = VisualAttentionController(self.attention.traits)
        self.recent_question.clear()
        self.discussed = None

    async def interrupt(self, reason, *, delay=1., notify=True):
        active, self.active = self.active, None
        self.target, self.destination, self.started = None, None, False
        self.phases.clear()
        self.until = self.clock() + delay
        if active:
            self.record("skill.interrupted", {"skill":active["skill"], "reason":reason})
            if notify:
                await self.publish("autonomy.cancel", id=active["id"])

    def candidate(self, emotion, goal, busy, *, preferred=None):
        self.emotion = emotion
        busy = busy or self.clock() < self.world.quiet_until
        return self.attention.select(self.world, self.clock(), emotion=emotion, goal=goal, busy=busy,
                                     origin=self.origin, topic=self.discussed if self.clock()<self.discussed_until else None,
                                     preferred=preferred)

    async def drive(self, obj):
        now = self.clock()
        if self.target and obj and not obj.localized and (
                (self.active and self.active["skill"] not in {"observe","return_to_idle"})
                or any(s not in {"observe","return_to_idle"} for s in self.phases)):
            await self.interrupt("uncertain_location", delay=.1)
        if self.target and (not obj or obj.id != self.target or
                            self.destination and dist(center(obj.bounds), self.destination) > .08):
            await self.interrupt("target_changed", delay=.1)
        if self.active:
            if now > self.deadline:
                await self.interrupt("renderer_timeout", delay=5.)
            return self.active is not None
        if not obj or now < self.until:
            return False
        if not self.target:
            self.phases = examination(obj, self.skills, self.world.display, origin=self.origin,
                                      emotion=self.emotion, topic=self.discussed if now < self.discussed_until else None)
            if not self.phases:
                return False
            self.target = obj.id
            self.destination = center(obj.bounds)
        if self.phases:
            skill = self.phases.pop(0)
            duration = {"approach":61., "observe":1.3, "crouch_and_examine":4.5, "lean_forward":3.,
                        "point_at":2.2, "turn_toward":1.0, "turn_back_to_camera":1.0, "return_to_idle":1.0}[skill]
            payload = dict(id=self.id_factory(), skill=skill, duration=duration)
            if obj.localized and self.world.display and skill not in {"return_to_idle","turn_back_to_camera"}:
                x, y = self.destination
                payload["target"] = dict(x=x, y=y, display=self.world.display, box=list(obj.bounds))
            self.active, self.started, self.deadline = payload, False, now+duration+4
            self.record("skill.issued", {"skill":skill, "id":payload["id"]})
            await self.publish("autonomy.skill", **payload)
            return True
        return False

    def receipt(self, payload):
        if not self.active or self.active["id"] != payload["id"]:
            return False
        status, skill = payload["status"], self.active["skill"]
        if status == "started":
            self.started = True
            return True
        if status == "completed" and not self.started:
            return True
        obj = self.world.objects.get(self.target)
        evidence = {"skill":skill, "id":self.active["id"]}
        detail = payload.get("detail")
        if detail in RECEIPT_DETAILS:
            evidence["detail"] = detail
        self.record("skill." + status, evidence)
        self.active, self.started = None, False
        if status != "completed":
            # Never advance to physical inspection if the approach was refused.
            if obj:
                obj.failures += 1
                obj.retry_at = self.clock() + min(300., 15. * 2**min(obj.failures, 5))
                self.until = self.clock() + 1
                self.attention.selected = None
            self.target = None
            self.phases.clear()
            return True
        if skill == "approach":
            self.origin = self.destination
        if obj and skill in {"observe", "lean_forward", "crouch_and_examine", "point_at"}:
            obj.observed_at = self.clock()
        if not self.phases:
            if obj:
                obj.explored_at = self.clock()
            self.target = None
        return True

    def _question_for(self, obj, now):
        if now < max(self.until, self.world.quiet_until):
            return None
        focus = self.target or self.attention.selected
        if focus and focus != obj.id:
            return None
        if not focus and (obj.observed_at is None or now - obj.observed_at > 90):
            return None
        if obj.kind == self.discussed and now < self.discussed_until:
            return None
        if now - self.recent_question.get(obj.kind, -1e20) < 1800:
            return None
        return question(obj, now)

    def initiative(self, ignored_intent=None):
        """Offer a grounded topic. Checking or rejecting an offer does not spend it."""
        now = self.clock()
        # With no active focus, prefer the most recently inspected subject.
        objects = sorted(self.world.objects.values(), key=lambda obj: obj.observed_at
                         if obj.observed_at is not None else -float("inf"), reverse=True)
        for obj in objects:
            intent = self._question_for(obj, now)
            if intent and intent != ignored_intent:
                return VisualQuestion(intent, obj.id)
        return None

    def is_current(self, proposal):
        obj = self.world.objects.get(proposal.target_id)
        return obj is not None and self._question_for(obj, self.clock()) == proposal.intent

    def delivered(self, proposal):
        obj = self.world.objects.get(proposal.target_id)
        if obj and not obj.asked:
            obj.asked = True
            self.recent_question[obj.kind] = self.clock()
