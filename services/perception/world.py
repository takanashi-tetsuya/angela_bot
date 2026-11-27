"""An in-memory, source-relative scene. Pixels, titles and OCR never enter the world model."""
from dataclasses import dataclass
from math import hypot, isfinite
from uuid import uuid4

import numpy as np

KINDS = frozenset({"chart", "code_editor", "document", "image", "panel"})
APPEARANCES = {"unknown","bars","line_plot","table","text_lines","syntax","photo","diagram","controls"}
FULL = (0., 0., 1., 1.)


def box(value):
    if len(value) != 4 or any(type(n) not in (int, float) or not isfinite(n) for n in value):
        raise ValueError("Invalid normalized rectangle")
    x, y, right, bottom = value
    if not (0 <= x < right <= 1 and 0 <= y < bottom <= 1):
        raise ValueError("Invalid normalized bounds")
    return tuple(float(n) for n in value)


def center(bounds):
    x, y, right, bottom = bounds
    return ((x + right) / 2, (y + bottom) / 2)


def inside(point, bounds):
    return bounds[0] <= point[0] <= bounds[2] and bounds[1] <= point[1] <= bounds[3]


def overlap(a, b):
    area = max(0, min(a[2], b[2])-max(a[0], b[0])) * max(0, min(a[3], b[3])-max(a[1], b[1]))
    union = (a[2]-a[0])*(a[3]-a[1]) + (b[2]-b[0])*(b[3]-b[1]) - area
    return area / union if union else 0.


def within(region, relative):
    """Map coordinates inside a crop back to its source. Both rectangles are xyxy."""
    x, y, right, bottom = box(region)
    a, b, c, d = box(relative)
    return box((x+(right-x)*a, y+(bottom-y)*b, x+(right-x)*c, y+(bottom-y)*d))


@dataclass(frozen=True)
class Detection:
    kind: str
    bounds: tuple
    confidence: float
    appearance: str = "unknown"
    localized: bool = True

    def __post_init__(self):
        if self.kind not in KINDS or self.appearance not in APPEARANCES or not isfinite(self.confidence) or not 0 <= self.confidence <= 1:
            raise ValueError("Unsupported visual observation")
        object.__setattr__(self, "bounds", box(self.bounds))


@dataclass
class VisualObject:
    id: str
    kind: str
    bounds: tuple
    confidence: float
    first_seen: float
    last_seen: float
    changed_at: float
    appearance: str = "unknown"
    sightings: int = 1
    edits: int = 0
    edited_at: float = 0.
    explored_at: float | None = None
    observed_at: float | None = None
    asked: bool = False
    retry_at: float = 0.
    failures: int = 0
    localized: bool = True


class DesktopWorld:
    def __init__(self, id_factory=lambda: uuid4().hex):
        self.id_factory = id_factory
        self.objects = {}
        self.display = ""
        self.sequence = 0
        self.last_observation = None
        self.quiet_until = 0.

    def clear(self):
        self.objects.clear()
        self.display = ""
        self.last_observation = None
        self.quiet_until = 0.
        self.sequence += 1

    def update(self, detections, now, *, display="", region=FULL, changed=None):
        """Match equal semantic categories one-to-one. A partial scan only replaces its own region."""
        if self.display != display:
            self.clear()
        self.display = display
        self.sequence += 1
        self.last_observation = now
        items = [d for d in detections if d.confidence >= .50][:24]
        prior = [obj for obj in self.objects.values() if inside(center(obj.bounds), region)]
        edges = []
        for index, d in enumerate(items):
            for obj in prior:
                if d.kind != obj.kind:
                    continue
                iou = overlap(d.bounds, obj.bounds)
                distance = hypot(*(a-b for a,b in zip(center(obj.bounds), center(d.bounds))))
                if iou > .12 or distance < .18 or (
                        len([p for p in prior if p.kind == d.kind]) == 1 and sum(i.kind == d.kind for i in items) == 1):
                    feature_match = .12 if d.appearance != "unknown" and obj.appearance == d.appearance else 0.
                    edges.append((iou - .3 * distance + feature_match, index, obj.id))
        matched, seen = {}, set()
        for _, index, key in sorted(edges, reverse=True):
            if index not in matched and key not in seen:
                matched[index] = key
                seen.add(key)
        for i, d in enumerate(items):
            if i in matched:
                obj = self.objects[matched[i]]
                if overlap(obj.bounds, d.bounds) < .65 or (d.localized and not obj.localized):
                    obj.changed_at = now
                    obj.retry_at = 0.
                if changed and inside(center(changed), d.bounds):
                    obj.edits += 1
                    obj.edited_at = now
                    if obj.appearance != d.appearance or (now-obj.changed_at > 90 and overlap(changed,d.bounds) > .08):
                        obj.changed_at = now
                obj.bounds, obj.confidence, obj.last_seen = d.bounds, d.confidence, now
                obj.appearance = d.appearance
                obj.sightings += 1
                obj.localized = d.localized
            elif len(self.objects) < 64:
                key = self.id_factory()
                self.objects[key] = VisualObject(key, d.kind, d.bounds, d.confidence, now, now, now, d.appearance,
                                                 localized=d.localized)
        for old in prior:
            if old.id not in seen:
                self.objects.pop(old.id, None)


class FrameDifference:
    """Keep one coarse in-memory thumbnail. Return a padded dirty rectangle in crop coordinates."""
    def __init__(self):
        self.previous = None
        self.changed_fraction = 0.

    def scan(self, pixels):
        if pixels.dtype != np.uint8 or pixels.ndim != 3 or pixels.shape[2] != 3 or min(pixels.shape[:2]) < 1:
            raise ValueError("Expected RGB pixels")
        h, w = pixels.shape[:2]
        # Area sampling averages individual pixels and suppresses tiny cursor movements.
        ny, nx = min(18, h), min(32, w)
        x_edges = np.arange(nx + 1) * w // nx
        y_edges = np.arange(ny + 1) * h // ny
        if h % ny == 0 and w % nx == 0:
            small = pixels.reshape(ny,h//ny,nx,w//nx,3).mean(axis=(1,3)).astype(np.int16)
        else:
            # Crops and fractional-scale outputs need not divide evenly into cells.
            # Include the last row/column and map each cell to its actual pixel bounds.
            totals = np.add.reduceat(pixels, y_edges[:-1], axis=0, dtype=np.int64)
            totals = np.add.reduceat(totals, x_edges[:-1], axis=1)
            area = np.diff(y_edges)[:,None] * np.diff(x_edges)[None,:]
            small = (totals // area[:,:,None]).astype(np.int16)
        old, self.previous = self.previous, small
        if old is None or old.shape != small.shape:
            self.changed_fraction = 0.
            return FULL
        mask = np.max(np.abs(small-old), axis=2) >= 15
        ys, xs = np.nonzero(mask)
        self.changed_fraction = len(xs) / mask.size
        if len(xs) < 2:
            # Compare against the last accepted sample so gradual changes accumulate.
            self.previous = old
            return None
        return (int(x_edges[max(0, int(xs.min())-1)]) / w, int(y_edges[max(0, int(ys.min())-1)]) / h,
                int(x_edges[min(nx, int(xs.max())+2)]) / w, int(y_edges[min(ny, int(ys.max())+2)]) / h)
