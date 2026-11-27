"""Collect independent confirmations only during one authorized observation interval."""
from dataclasses import dataclass

from packages.protocol.contracts.screen_activity import ACTIVITY_LABELS, MIN_CONFIDENCE, MIN_INTERVAL, ActivityObservation
from .world import overlap


@dataclass
class _Track:
    first_seen: float
    last_seen: float
    confidence: float
    bounds: tuple
    samples: int = 1
    changes: int = 0


class ObservationRecorder:
    def __init__(self):
        self.reset()

    def reset(self, since=None):
        self._since = since
        self._sequence = None
        self._tracks = {}
        self._last = {}

    def observe(self, world, now):
        """Return at most one compact receipt per kind. Cached objects aren't new measurements."""
        at = world.last_observation
        if (at is None or self._sequence == world.sequence or at > now
                or (self._since is not None and at <= self._since)):
            return ()
        self._sequence = world.sequence
        self._tracks = {key: track for key, track in self._tracks.items()
                        if key in world.objects and at - track.last_seen <= 300}
        candidates = {}
        for key, obj in world.objects.items():
            if obj.last_seen != at:
                continue
            if obj.kind not in ACTIVITY_LABELS or obj.confidence < MIN_CONFIDENCE or not obj.localized:
                self._tracks.pop(key, None)
                continue
            track = self._tracks.get(key)
            if track is None or overlap(track.bounds, obj.bounds) < .50:
                self._tracks[key] = _Track(at, at, obj.confidence, obj.bounds)
                continue
            if at <= track.last_seen:
                continue
            track.last_seen, track.bounds = at, obj.bounds
            track.samples = min(65535, track.samples + 1)
            track.confidence = min(track.confidence, obj.confidence)
            if obj.edits and obj.edited_at == at:
                track.changes = min(track.samples - 1, track.changes + 1)
            if at - track.first_seen < MIN_INTERVAL:
                continue
            evidence = ActivityObservation(obj.kind, track.first_seen, at, track.samples, track.changes, track.confidence)
            previous = self._last.get(obj.kind)
            # Persist new evidence of change promptly; refresh continuing activity every five minutes.
            if previous and at - previous.observed_at < 300 and (previous.changes or not evidence.changes):
                continue
            candidate = candidates.get(obj.kind)
            if not candidate or (evidence.changes, evidence.samples) > (candidate.changes, candidate.samples):
                candidates[obj.kind] = evidence
        self._last.update(candidates)
        return tuple(candidates.values())
