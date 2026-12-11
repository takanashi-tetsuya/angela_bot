"""Plan one short horizontal walk inside the work area KWin reports.

KWin asks for the next step every 150 ms with the window's current frame. A walk
moves at most WALK_LENGTH logical pixels in STEP-sized steps, only while the frame
is exactly where the previous step put it; any other change (a drag, a resize, a
different work area) ends the walk.
"""
from __future__ import annotations

from dataclasses import dataclass
from math import isfinite

STEP = 12
WALK_LENGTH = 96
STEP_INTERVAL = 0.12
WALK_COOLDOWN = 5.0
WALK_TIMEOUT = 3.0
PRECISION = 6


@dataclass(frozen=True)
class Rect:
    x: float
    y: float
    w: float
    h: float

    @classmethod
    def parse(cls, values: object) -> Rect:
        if not isinstance(values, list) or len(values) != 4:
            raise ValueError("invalid rectangle")
        if any(type(v) not in (int, float) or not isfinite(v) or abs(v) > 100000 for v in values):
            raise ValueError("invalid coordinates")
        if values[2] <= 0 or values[3] <= 0:
            raise ValueError("empty rectangle")
        # Fractional output scales report the same geometry with tiny rounding differences.
        return cls(*(round(v, PRECISION) for v in values))

    def contains(self, other: Rect) -> bool:
        return (self.x <= other.x and self.y <= other.y
                and other.x + other.w <= self.x + self.w and other.y + other.h <= self.y + self.h)


class Walk:
    def __init__(self) -> None:
        self.goal: float | None = None
        self.expected: Rect | None = None
        self.area: Rect | None = None
        self.started_at = float("-inf")
        self.last_step = float("-inf")
        self.direction = 1
        self.confirmed = False
        self.outcome = "idle"
        self.origin = 0.0
        self.dx = 0.0
        self.elapsed = 0.0

    @property
    def active(self) -> bool:
        return self.goal is not None

    def stop(self, outcome: str = "interrupted") -> None:
        self.goal = self.expected = None
        self.confirmed = False
        self.outcome = outcome

    def begin(self, frame: Rect, area: Rect, now: float) -> bool:
        if self.goal is not None or now - self.started_at < WALK_COOLDOWN or not area.contains(frame):
            return False
        left, right = area.x, area.x + area.w - frame.w
        direction = self.direction
        x = max(left, min(right, frame.x + direction * WALK_LENGTH))
        if abs(x - frame.x) < STEP:
            # Against an edge: turn around.
            direction = -direction
            x = max(left, min(right, frame.x + direction * WALK_LENGTH))
        if abs(x - frame.x) < 1:
            return False
        # Alternate directions so she stays around the same spot.
        self.direction = -direction
        self.goal = round(x, PRECISION)
        self.area, self.expected = area, frame
        self.started_at, self.last_step = now, float("-inf")
        self.origin, self.dx, self.elapsed = frame.x, 0.0, 0.0
        self.outcome = "pending"
        return True

    def advance(self, frame: Rect, area: Rect, now: float) -> float | None:
        """Return the next x for the window, or None when no move is due."""
        if self.goal is None:
            return None
        if now - self.started_at > WALK_TIMEOUT or frame != self.expected or area != self.area:
            self.stop()
            return None
        if frame.x - self.origin != self.dx:
            # Only geometry KWin actually applied counts toward the walk's progress.
            self.dx, self.elapsed = frame.x - self.origin, now - self.started_at
        if frame.x == self.goal:
            if not self.confirmed and self.dx:
                self.confirmed = True      # publish "walking" for one poll before "completed"
                return None
            self.stop("completed" if self.dx else "already_near")
            return None
        if self.last_step != float("-inf"):
            self.confirmed = True
        if now - self.last_step < STEP_INTERVAL:
            return None
        delta = self.goal - frame.x
        x = self.goal if abs(delta) <= STEP else frame.x + (STEP if delta > 0 else -STEP)
        self.expected = Rect(round(x, PRECISION), frame.y, frame.w, frame.h)
        self.last_step = now
        return self.expected.x
