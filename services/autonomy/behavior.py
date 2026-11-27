"""Local high-level choices. Timings are seconds, independent of rendering FPS."""
from dataclasses import dataclass
from math import isfinite
import random


@dataclass(frozen=True)
class Behavior:
    duration: tuple[int, int]
    cooldown: int
    preparation: float
    priority: int
    targets: tuple[str, ...]


BEHAVIORS = {
    "idle": Behavior((18, 48), 0, 0.4, 10, ("self",)),
    "observe": Behavior((5, 12), 22, 0.65, 24, ("room", "user")),
    "walk": Behavior((3, 12), 80, 0.9, 26, ("desktop",)),
    "sit": Behavior((12, 32), 60, 0.8, 20, ("self",)),
    "stretch": Behavior((3, 8), 95, 0.65, 22, ("self",)),
    "rest": Behavior((22, 60), 65, 0.7, 16, ("self",)),
}

GOALS = {"survey": ("observe", "walk"), "unwind": ("sit", "rest", "stretch"),
         "keep_company": ("observe", "idle")}


@dataclass(frozen=True)
class Intention:
    action: str
    target: str
    duration: float
    priority: int
    interruptible: bool
    goal: str


class ActionDirector:
    """Capability, context and physical action limits apply to both planners."""
    def __init__(self, rng: random.Random):
        self.rng = rng

    def candidates(self, capabilities, snapshot, now):
        available = {}
        history = snapshot.get("action_history", [])
        for action in BEHAVIORS.keys() & set(capabilities):
            # Only terminal receipts count, so interrupted or unavailable actions
            # are not silently learned as successes. Cool down failed attempts too.
            last = next((item for item in history if item["action"] == action), None)
            age = max(0., now - (last["ended"] or last["at"])) if last else float("inf")
            if action == "idle" or age >= BEHAVIORS[action].cooldown:
                available[action] = age
        return available

    def choose(self, capabilities, snapshot, now, emotion, seconds_idle, model=None):
        available = self.candidates(capabilities, snapshot, now)
        if not available:
            return None
        if model and model.action in available:
            rule = BEHAVIORS[model.action]
            if model.attention in rule.targets and isfinite(model.duration):
                return Intention(model.action, model.attention, max(rule.duration[0], min(model.duration, rule.duration[1])),
                                 min(model.priority, 60), model.interruptible, model.goal)

        goal = snapshot.get("current_goal")
        if goal not in GOALS:
            goal = "survey"
        recent = snapshot.get("action_history", [])
        last = recent[0]["action"] if recent else ""
        if emotion in {"sad", "angry", "relaxed"}:
            goal = "unwind"
        elif emotion in {"curious", "surprised"}:
            goal = "survey"
        elif seconds_idle < 45:
            goal = "keep_company"
        elif last in GOALS.get(goal, ()) and recent[0]["status"] == "completed":
            # Give a local goal multiple actions before moving to the next one.
            previous = [row["action"] for row in recent[:2] if row["status"] == "completed"]
            if len(set(previous) & set(GOALS.get(goal, ()))) >= 2:
                goal = {"survey":"unwind", "unwind":"keep_company", "keep_company":"survey"}[goal]

        weights = {}
        for action in sorted(available):
            match_goal = action in GOALS.get(goal, ())
            score = 3.0 if match_goal else 0.85
            if action == "idle":
                score += 1.5
            if last == "sit" and action == "rest":
                score += 2.0
            if last == "rest" and action == "stretch":
                score += 1.8
            if action == (snapshot.get("plan") or {}).get("next_action"):
                score += 2.4
            # Persisted outcomes discount repeated technical failures (for example
            # a window unable to walk at an edge), without permanently disabling it.
            attempts = [row for row in recent if row["action"] == action][:4]
            failures = sum(row["status"] in {"failed", "unavailable"} for row in attempts)
            score /= 1 + failures
            if action == last:
                score *= 0.12
            if action in [row["action"] for row in recent[:3]]:
                score *= 0.6
            weights[action] = score
        action = self.rng.choices(list(weights), list(weights.values()), k=1)[0]
        rule = BEHAVIORS[action]
        target = "user" if action == "observe" and seconds_idle < 45 else rule.targets[0]
        return Intention(action, target, self.rng.uniform(*rule.duration), rule.priority, True, goal)
