"""Local evidence that can cross from the screen observer into Angela's experience graph."""
from dataclasses import dataclass
from math import isfinite


ACTIVITY_LABELS = {
    "code_editor": "コードエディター",
    "chart": "グラフ",
    "document": "文書",
    "image": "画像",
}
MIN_CONFIDENCE = .80
MIN_INTERVAL = 5.
RECALL_WINDOW = 30 * 60


@dataclass(frozen=True, slots=True)
class ActivityObservation:
    kind: str
    first_seen: float
    observed_at: float
    samples: int
    changes: int
    confidence: float

    def __post_init__(self):
        if self.kind not in ACTIVITY_LABELS:
            raise ValueError("Unknown screen activity category")
        if not all(type(n) in (int, float) and isfinite(n) for n in
                   (self.first_seen, self.observed_at, self.confidence)):
            raise ValueError("Invalid screen activity measurement")
        if self.first_seen < 0 or self.observed_at - self.first_seen < MIN_INTERVAL:
            raise ValueError("An observation requires separate confirmations")
        if type(self.samples) is not int or not 2 <= self.samples <= 65535:
            raise ValueError("Invalid confirmation count")
        if type(self.changes) is not int or not 0 <= self.changes < self.samples:
            raise ValueError("Invalid observed change count")
        if not MIN_CONFIDENCE <= self.confidence <= 1:
            raise ValueError("Insufficient recognition confidence")

    @property
    def key(self):
        return self.kind, self.observed_at

    def description(self):
        label = ACTIVITY_LABELS[self.kind]
        if self.changes:
            return f"{label}が見えていて、その領域の表示が変わっていたわ。"
        return f"{label}が繰り返し見えていたわ。"
