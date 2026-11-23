"""Plan short horizontal walks in compositor-provided logical work areas."""
from dataclasses import dataclass
from math import isfinite

STEP = 12
WALK_LENGTH = 96
STEP_INTERVAL = 0.12
WALK_COOLDOWN = 5.0
WALK_TIMEOUT = 3.0
GEOMETRY_PRECISION = 6


@dataclass(frozen=True)
class Rect:
    x: float
    y: float
    w: float
    h: float

    @classmethod
    def parse(cls, values):
        if not isinstance(values, list) or len(values) != 4:
            raise ValueError("Invalid rectangle")
        if any(type(v) not in (int, float) or abs(v) > 100000 or not isfinite(v) for v in values):
            raise ValueError("Invalid logical coordinates")
        if values[2] <= 0 or values[3] <= 0:
            raise ValueError("Empty rectangle")
        # Fractional-scale outputs can report the same geometry with tiny binary rounding differences.
        return cls(*(round(v, GEOMETRY_PRECISION) for v in values))

    def contains(self, window):
        return (self.x <= window.x and self.y <= window.y
                and window.x + window.w <= self.x + self.w and window.y + window.h <= self.y + self.h)


class Walk:
    """One bounded run. Geometry changes or unconfirmed steps cancel the run."""

    def __init__(self):
        self.goal = None
        self.expected = None
        self.area = None
        self.last_request = float("-inf")
        self.last_step = float("-inf")
        self.direction = 1
        self.confirmed = False

    def stop(self):
        self.goal = None
        self.expected = None
        self.confirmed = False

    def begin(self, frame, area, now):
        if self.goal is not None or now - self.last_request < WALK_COOLDOWN or not area.contains(frame):
            return False
        left, right = area.x, area.x + area.w - frame.w
        target = max(left, min(right, frame.x + self.direction * WALK_LENGTH))
        if abs(target - frame.x) < STEP:
            alternate = max(left, min(right, frame.x - self.direction * WALK_LENGTH))
            if abs(alternate - frame.x) > abs(target - frame.x):
                target = alternate
                self.direction *= -1
        if abs(target - frame.x) < 1:
            return False
        self.goal, self.area, self.expected = round(target, GEOMETRY_PRECISION), area, frame
        self.last_request = now
        self.last_step = float("-inf")
        self.direction *= -1
        return True

    def advance(self, frame, area, now):
        if self.goal is None:
            return None
        if now - self.last_request > WALK_TIMEOUT or frame != self.expected or area != self.area:
            self.stop()
            return None
        if frame.x == self.goal:
            if not self.confirmed:
                # A narrow work area may fit only one step. Publish its confirmation for one poll.
                self.confirmed = True
                return None
            self.stop()
            return None
        if self.last_step != float("-inf"):
            self.confirmed = True
        if now - self.last_step < STEP_INTERVAL:
            return None
        distance = max(-STEP, min(STEP, self.goal - frame.x))
        self.expected = Rect(round(frame.x + distance, GEOMETRY_PRECISION), frame.y, frame.w, frame.h)
        self.last_step = now
        return self.expected.x
