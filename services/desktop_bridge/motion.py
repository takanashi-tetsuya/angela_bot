"""Plan bounded 2D walks in compositor-provided logical work areas."""
from dataclasses import dataclass
from math import ceil, floor, hypot, isfinite

STEP = 12
WALK_LENGTH = 96
STEP_INTERVAL = 0.12
WALK_COOLDOWN = 5.0
WALK_TIMEOUT = 3.0
APPROACH_TIMEOUT = 60.0
APPROACH_LENGTH = 3600.0
TARGET_CLEARANCE = 18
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

    def entry_point(self, frame):
        """Closest reachable origin on the window's logical pixel grid, with visible overlap."""
        if (frame.w > self.w or frame.h > self.h or frame.x >= self.x + self.w or frame.x + frame.w <= self.x
                or frame.y >= self.y + self.h or frame.y + frame.h <= self.y):
            return None
        def correction(pos, start, room):
            lo, hi = ceil(round(start-pos, GEOMETRY_PRECISION)), floor(round(start+room-pos, GEOMETRY_PRECISION))
            return max(lo, min(0, hi)) if lo <= hi else None
        dx = correction(frame.x, self.x, self.w - frame.w)
        dy = correction(frame.y, self.y, self.h - frame.h)
        if dx is None or dy is None:
            return None
        return round(frame.x + dx, GEOMETRY_PRECISION), round(frame.y + dy, GEOMETRY_PRECISION)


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
        self.outcome = "idle"
        self.origin_x = self.origin_y = 0.0
        self.dx = self.dy = self.elapsed = 0.0
        self.goal_y = 0.0
        self.planar = False
        self.clears_box = None

    def stop(self, outcome="interrupted"):
        self.goal = None
        self.expected = None
        self.confirmed = False
        self.outcome = outcome

    def begin(self, frame, area, now, target=None, bounds=None):
        if self.goal is not None or now - self.last_request < WALK_COOLDOWN:
            return False
        inside = area.contains(frame)
        if not inside and target is None:
            return False
        left, right = area.x, area.x + area.w - frame.w
        self.planar = target is not None
        self.clears_box = None
        if self.planar:
            # Four possible stances keep the point outside the pet window. Work in
            # logical pixels and preserve its original fractional placement grid.
            if not isinstance(target,(tuple,list)) or len(target) != 2 or any(type(v) not in (int,float) for v in target):
                return False
            px, py = target
            if not area.x <= px <= area.x + area.w or not area.y <= py <= area.y + area.h:
                return False
            entry = (frame.x, frame.y) if inside else area.entry_point(frame)
            if entry is None:
                return False
            if bounds is not None and (not isinstance(bounds,(tuple,list)) or len(bounds) != 4
                    or not all(type(v) in (int,float) and abs(v) <= 200000 and isfinite(v) for v in bounds)
                    or not (bounds[0] < bounds[2] and bounds[1] < bounds[3]
                            and bounds[0] <= px <= bounds[2] and bounds[1] <= py <= bounds[3])):
                return False
            clamp_x = max(left, min(right, px - frame.w / 2))
            clamp_y = max(area.y, min(area.y + area.h - frame.h, py - frame.h * 0.43))
            def reachable(region):
                x0, y0, x1, y1 = region
                # Reduce clearance on tight outputs before giving up the whole box.
                # Keep a full pixel of separation even after rounding to the window grid.
                for margin in range(TARGET_CLEARANCE, 0, -1):
                    stances = ((x0 - frame.w - margin, clamp_y), (x1 + margin, clamp_y),
                               (clamp_x, y0 - frame.h - margin), (clamp_x, y1 + margin))
                    choices = []
                    for gx, gy in stances:
                        gx, gy = frame.x + round(gx - frame.x), frame.y + round(gy - frame.y)
                        if area.contains(Rect(gx, gy, frame.w, frame.h)):
                            choices.append((hypot(gx - entry[0], gy - entry[1]), gx, gy))
                    if choices:
                        return choices
                return []
            valid = []
            if bounds is not None:
                valid = reachable(bounds)
                self.clears_box = bool(valid)
            if not valid:
                valid = reachable((px, py, px, py))
            if not valid:
                return False
            length, x, y = min(valid)
            if length + hypot(entry[0] - frame.x, entry[1] - frame.y) > APPROACH_LENGTH:
                return False
        else:
            x = max(left, min(right, frame.x + self.direction * WALK_LENGTH))
            if abs(x - frame.x) < STEP:
                alternate = max(left, min(right, frame.x - self.direction * WALK_LENGTH))
                if abs(alternate - frame.x) > abs(x - frame.x):
                    x = alternate
                    self.direction *= -1
            y = frame.y
        if not self.planar and hypot(x - frame.x, y - frame.y) < 1:
            return False
        self.goal, self.goal_y = round(x, GEOMETRY_PRECISION), round(y, GEOMETRY_PRECISION)
        self.area, self.expected = area, frame
        self.last_request = now
        self.origin_x, self.origin_y = frame.x, frame.y
        self.dx = self.dy = self.elapsed = 0.0
        self.last_step = float("-inf")
        self.outcome = "pending"
        if not self.planar:
            self.direction *= -1
        return True

    def advance(self, frame, area, now):
        if self.goal is None:
            return None
        if now - self.last_request > (APPROACH_TIMEOUT if self.planar else WALK_TIMEOUT) or frame != self.expected or area != self.area:
            self.stop()
            return None
        # Only accepted compositor geometry contributes to presentation timing.
        if (frame.x - self.origin_x, frame.y - self.origin_y) != (self.dx, self.dy):
            self.dx, self.dy, self.elapsed = frame.x - self.origin_x, frame.y - self.origin_y, now - self.last_request
        if frame.x == self.goal and frame.y == self.goal_y:
            if not self.confirmed and (self.dx or self.dy):
                # A narrow work area may fit only one step. Publish its confirmation for one poll.
                self.confirmed = True
                return None
            self.stop("completed" if self.dx or self.dy else "already_near")
            return None
        if self.last_step != float("-inf"):
            self.confirmed = True
        if now - self.last_step < STEP_INTERVAL:
            return None
        destination = (self.goal, self.goal_y)
        if not area.contains(frame):
            destination = area.entry_point(frame) if self.planar else None
            if destination is None:
                self.stop()
                return None
        dx, dy = destination[0] - frame.x, destination[1] - frame.y
        ratio = min(1., STEP / max(1e-6, hypot(dx, dy)))
        # Integer logical deltas preserve the origin grid at any output scale.
        if self.planar:
            x = frame.x + int(dx * ratio + (1e-6 if dx >= 0 else -1e-6))
            y = frame.y + int(dy * ratio + (1e-6 if dy >= 0 else -1e-6))
            if hypot(dx, dy) <= STEP:
                x, y = destination
        else:
            x, y = frame.x + dx * ratio, frame.y
        self.expected = Rect(round(x, GEOMETRY_PRECISION), round(y, GEOMETRY_PRECISION), frame.w, frame.h)
        self.last_step = now
        return [self.expected.x, self.expected.y] if self.planar else self.expected.x
