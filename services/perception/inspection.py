"""Categorical evidence from one user-requested look at the shared source."""
from dataclasses import dataclass, replace
from math import ceil, floor

from .world import APPEARANCES, KINDS, within


@dataclass(frozen=True)
class ObservedRegion:
    kind: str
    appearance: str
    confidence: float


@dataclass(frozen=True)
class InspectionResult:
    state: str
    objects: tuple[ObservedRegion, ...] = ()

    @classmethod
    def from_detections(cls, detections):
        seen = set()
        objects = []
        for d in sorted(detections, key=lambda d: d.confidence, reverse=True):
            key = (d.kind, d.appearance)
            if (key in seen or d.kind not in KINDS or d.appearance not in APPEARANCES
                    or d.confidence < .78 or d.kind == "panel" and d.appearance != "controls"):
                continue
            seen.add(key)
            objects.append(ObservedRegion(d.kind, d.appearance, d.confidence))
        return cls("confirmed", tuple(objects[:6])) if objects else cls("unconfirmed")


async def refine_once(vision, frame, detections):
    """Reinspect a credible bounded region when the full view is ambiguous."""
    if any(d.kind != "panel" and d.confidence >= .78 for d in detections):
        return detections
    h, w = frame.shape[:2]
    for d in sorted(detections, key=lambda d: d.confidence, reverse=True):
        x, y, r, b = d.bounds
        if not d.localized or d.confidence < .5 or not .04 <= (r-x)*(b-y) <= .75:
            continue
        left, top, right, bottom = floor(w*x), floor(h*y), ceil(w*r), ceil(h*b)
        if min(right-left, bottom-top) < 16:
            continue
        crop_bounds = (left/w, top/h, right/w, bottom/h)
        detail = await vision.detect(frame[top:bottom, left:right], privacy_context=frame)
        return [*detections, *(replace(item, bounds=within(crop_bounds, item.bounds)) for item in detail)]
    return detections
