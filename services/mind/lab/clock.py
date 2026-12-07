"""Bounded, reproducible independent-time experiment.

A deterministic reference dynamical system, not a trained language model or a
claim of consciousness. Every call to advance represents explicit lab time.
No external services, production data, or actions are available here.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Iterable


@dataclass(frozen=True)
class ClockState:
    tick: int
    hidden: tuple[float, ...]


class ReferenceClock:
    """Small leaky recurrent baseline with separately injected observations."""
    def __init__(self, weights: Iterable[Iterable[float]], *, leak: float = 0.2):
        self.weights = tuple(tuple(float(x) for x in row) for row in weights)
        self.width = len(self.weights)
        if not 1 <= self.width <= 128 or any(len(row) != self.width for row in self.weights):
            raise ValueError("expected a nonempty square matrix of width <=128")
        if not all(math.isfinite(x) for row in self.weights for x in row):
            raise ValueError("weights must be finite")
        if not math.isfinite(leak) or not 0 < leak <= 1:
            raise ValueError("leak must be in (0,1]")
        self.leak = leak

    def initial(self) -> ClockState:
        return ClockState(0, (0.0,) * self.width)

    def _validate(self, state: ClockState) -> None:
        if type(state.tick) is not int or state.tick < 0 or len(state.hidden) != self.width:
            raise ValueError("incompatible clock state")
        if not all(math.isfinite(x) and abs(x) <= 1 for x in state.hidden):
            raise ValueError("invalid hidden state")

    def advance(self, state: ClockState, *, ticks: int = 1,
                observation: Iterable[float] | None = None) -> ClockState:
        self._validate(state)
        if type(ticks) is not int or not 0 <= ticks <= 10000:
            raise ValueError("ticks must be bounded")
        cue = (0.0,) * self.width if observation is None else tuple(float(x) for x in observation)
        if len(cue) != self.width or not all(math.isfinite(x) for x in cue):
            raise ValueError("invalid observation")
        if ticks == 0 and observation is not None:
            raise ValueError("cannot consume an observation without a tick")
        h = state.hidden
        for step in range(ticks):
            # The same recurrence runs during silence. An observation is a one-time perturbation,
            # not a repeated pseudo-token and not a request to generate a response.
            drive = cue if step == 0 else (0.0,) * self.width
            h = tuple((1 - self.leak) * old + self.leak * math.tanh(
                math.fsum(w * x for w, x in zip(row, h)) + stimulus
            ) for old, row, stimulus in zip(h, self.weights, drive))
        return ClockState(state.tick + ticks, h)
