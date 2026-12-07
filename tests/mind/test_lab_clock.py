import json
import unittest
from dataclasses import asdict

from services.mind.lab.clock import ClockState, ReferenceClock


class IndependentClockTests(unittest.TestCase):
    def setUp(self):
        self.core = ReferenceClock(((0.3, -0.9), (0.9, 0.3)))

    def test_silent_ticks_evolve_after_observation(self):
        a = self.core.advance(self.core.initial(), observation=(1., 0.))
        b = self.core.advance(a, ticks=10)
        self.assertEqual(b.tick, 11)
        self.assertNotEqual(a.hidden, b.hidden)
        self.assertNotEqual(b.hidden, self.core.advance(self.core.initial(), ticks=11).hidden)

    def test_chunking_does_not_reinject_observation(self):
        a = self.core.advance(self.core.initial(), ticks=8, observation=(1., 0.))
        b = self.core.advance(self.core.advance(self.core.initial(), observation=(1., 0.)), ticks=7)
        self.assertEqual(a, b)

    def test_checkpoint_continuation_is_exact(self):
        state = self.core.advance(self.core.initial(), ticks=12, observation=(0., 1.))
        payload = json.loads(json.dumps(asdict(state)))
        restored = ClockState(payload['tick'], tuple(payload['hidden']))
        self.assertEqual(self.core.advance(state, ticks=50), self.core.advance(restored, ticks=50))

    def test_zero_tick_does_not_move_clock(self):
        self.assertEqual(self.core.initial(), self.core.advance(self.core.initial(), ticks=0))
        with self.assertRaises(ValueError):
            self.core.advance(self.core.initial(), ticks=0, observation=(1., 0.))

    def test_nonfinite_and_unbounded_inputs_rejected(self):
        with self.assertRaises(ValueError):
            self.core.advance(self.core.initial(), ticks=10001)
        with self.assertRaises(ValueError):
            self.core.advance(self.core.initial(), observation=(float('nan'), 0.))
        with self.assertRaises(ValueError):
            self.core.advance(ClockState(0, (2., 0.)))


if __name__ == '__main__':
    unittest.main()
