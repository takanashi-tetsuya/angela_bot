"""Finite synthetic association experiment (no desktop, HTTP, or tool access).

The two stores here are explicit experimental baselines, not a reproduction
of CMM or a pretrained language model. Only the cue projection is learned.
"""
from __future__ import annotations

from dataclasses import dataclass
import numpy as np


@dataclass(frozen=True)
class CueEncoder:
    """A ridge-regression readout from a noisy cue into a shared key space."""
    projection: np.ndarray

    def __post_init__(self):
        p = np.asarray(self.projection, dtype=np.float64)
        if p.ndim != 2 or not (1 <= p.shape[0] <= 256 and 1 <= p.shape[1] <= 256):
            raise ValueError("invalid projection dimensions")
        if not np.isfinite(p).all():
            raise ValueError("nonfinite projection")
        p = p.copy()
        p.setflags(write=False)
        object.__setattr__(self, "projection", p)

    @classmethod
    def fit(cls, cues, keys, *, ridge=1e-2):
        x, y = np.asarray(cues, dtype=float), np.asarray(keys, dtype=float)
        if x.ndim != 2 or y.ndim != 2 or len(x) != len(y) or not len(x):
            raise ValueError("expected paired 2D training samples")
        if not np.isfinite(x).all() or not np.isfinite(y).all() or not np.isfinite(ridge) or ridge <= 0:
            raise ValueError("invalid training samples or regularizer")
        return cls(np.linalg.solve(x.T @ x + ridge * np.eye(x.shape[1]), x.T @ y))

    def encode(self, cue):
        x = np.asarray(cue, dtype=float)
        if x.shape != (self.projection.shape[0],) or not np.isfinite(x).all():
            raise ValueError("invalid cue")
        return x @ self.projection


class AssociationLab:
    """An explicit long-term slot store and short-term two-step query state.

    Each call to tick advances internal time independently of observations.
    New cue submission and memory writes are explicit caller operations.
    Synthetic only; not connected to real user data or model actions.
    """
    def __init__(self, encoder: CueEncoder, *, capacity=32):
        if type(capacity) is not int or not 1 <= capacity <= 1024:
            raise ValueError("invalid capacity")
        self.encoder, self.capacity = encoder, capacity
        self.rows = {}
        self.time = 0
        self.pending = None
        self.answer = None
        self.trace = []

    def _key(self, key):
        x = np.asarray(key, dtype=float)
        if x.shape != (self.encoder.projection.shape[1],) or not np.isfinite(x).all():
            raise ValueError("invalid key")
        norm = np.linalg.norm(x)
        if not np.isfinite(norm) or norm == 0:
            raise ValueError("zero or invalid key")
        return x / norm

    def write(self, row_id: str, key, *, next_cue=None, value=None):
        if not isinstance(row_id, str) or not row_id or len(row_id) > 128:
            raise ValueError("invalid identifier")
        if (next_cue is None) == (value is None):
            raise ValueError("write exactly one cue or terminal value")
        if row_id not in self.rows and len(self.rows) == self.capacity:
            raise ValueError("memory full")
        cue = None if next_cue is None else np.asarray(next_cue, dtype=float)
        if cue is not None:
            self.encoder.encode(cue)
        if value is not None and (type(value) is not int or not 0 <= value < 2**31):
            raise ValueError("invalid terminal")
        self.rows[row_id] = (self._key(key), None if cue is None else cue.copy(), value)

    def forget(self, row_id):
        # A deleted association must not survive in an in-flight query or answer.
        if row_id in self.rows:
            del self.rows[row_id]
            self.pending, self.answer, self.trace = None, None, []

    def start(self, cue):
        query = np.asarray(cue, dtype=float)
        self.encoder.encode(query)
        self.pending = (query.copy(), 0)
        self.answer, self.trace = None, []

    def tick(self, count=1):
        if type(count) is not int or not 0 <= count <= 10000:
            raise ValueError("invalid tick count")
        for _ in range(count):
            self.time += 1
            if self.pending is None:
                continue
            cue, depth = self.pending
            if not self.rows:
                self.pending = None
                continue
            try:
                query = self._key(self.encoder.encode(cue))
            except ValueError:
                self.pending = None
                continue
            row_id, (key, next_cue, value) = max(
                sorted(self.rows.items()), key=lambda pair: float(pair[1][0] @ query))
            # Abstain rather than treating the nearest unrelated row as an answer.
            if float(key @ query) < 0.5:
                self.pending = None
                continue
            self.trace.append(row_id)
            if value is not None:
                self.answer, self.pending = value, None
            elif depth == 0:
                self.pending = (next_cue.copy(), 1)
            else:
                self.pending = None  # no unbounded traversals
        return self.answer

    def snapshot(self):
        return {
            "version": 1, "time": self.time, "capacity": self.capacity,
            "projection": self.encoder.projection.tolist(),
            "rows": [{"id": row_id, "key": k.tolist(),
                      "next_cue": None if c is None else c.tolist(), "value": v}
                     for row_id, (k, c, v) in sorted(self.rows.items())],
            "pending": None if self.pending is None else [self.pending[0].tolist(), self.pending[1]],
            "answer": self.answer, "trace": list(self.trace),
        }

    @classmethod
    def restore(cls, snap):
        if snap.get("version") != 1:
            raise ValueError("unknown checkpoint version")
        result = cls(CueEncoder(snap["projection"]), capacity=snap["capacity"])
        if type(snap["time"]) is not int or snap["time"] < 0:
            raise ValueError("invalid time")
        result.time = snap["time"]
        for row in snap["rows"]:
            if row["id"] in result.rows:
                raise ValueError("duplicate row")
            result.write(row["id"], row["key"], next_cue=row["next_cue"], value=row["value"])
        if snap["pending"] is not None:
            cue, depth = snap["pending"]
            if type(depth) is not int or depth not in (0, 1):
                raise ValueError("invalid query depth")
            result.start(cue)
            result.pending = (result.pending[0], depth)
        answer = snap["answer"]
        if answer is not None and (type(answer) is not int or not 0 <= answer < 2**31):
            raise ValueError("invalid answer")
        trace = snap["trace"]
        if not isinstance(trace, list) or len(trace) > 2 or not all(k in result.rows for k in trace):
            raise ValueError("invalid trace")
        result.answer, result.trace = answer, list(trace)
        return result
