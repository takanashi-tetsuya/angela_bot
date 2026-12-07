import json
import unittest
import numpy as np

from services.mind.lab.memory import AssociationLab, CueEncoder
from scripts.benchmark_persistent_cognition import evaluate


class MemoryLabTests(unittest.TestCase):
    def setUp(self):
        self.lab = AssociationLab(CueEncoder(np.eye(4)), capacity=4)
        self.keys = np.eye(4)
        self.lab.write("a", self.keys[0], next_cue=self.keys[2])
        self.lab.write("b", self.keys[1], next_cue=self.keys[3])
        self.lab.write("c", self.keys[2], value=15)
        self.lab.write("d", self.keys[3], value=29)

    def test_independent_clock_and_two_hop(self):
        self.lab.start(self.keys[0])
        self.assertIsNone(self.lab.tick())
        self.assertEqual(self.lab.trace, ["a"])
        self.assertEqual(self.lab.tick(), 15)
        self.assertEqual(self.lab.trace, ["a", "c"])
        self.assertEqual(self.lab.tick(100), 15)
        self.assertEqual(self.lab.time, 102)

    def test_checkpoint_mid_query(self):
        self.lab.start(self.keys[1])
        self.lab.tick()
        restored = AssociationLab.restore(json.loads(json.dumps(self.lab.snapshot())))
        self.assertEqual(restored.tick(), self.lab.tick())
        self.assertEqual(restored.trace, ["b", "d"])

    def test_update_changes_answer(self):
        self.lab.write("c", self.keys[2], value=19)
        self.lab.start(self.keys[0])
        self.assertEqual(self.lab.tick(2), 19)

    def test_forget_invalidates_in_flight_and_answer(self):
        self.lab.start(self.keys[0])
        self.lab.tick()
        self.lab.forget("c")
        self.assertIsNone(self.lab.tick(2))
        self.assertNotIn("c", self.lab.rows)
        self.assertEqual(self.lab.trace, [])
        self.lab.start(self.keys[0])
        self.assertIsNone(self.lab.tick(2))
        self.assertEqual(self.lab.trace, ["a"])

    def test_capacity_and_invalid_input(self):
        with self.assertRaises(ValueError):
            self.lab.write("e", self.keys[3], value=1)
        with self.assertRaises(ValueError):
            self.lab.start([float("nan")] * 4)
        with self.assertRaises(ValueError):
            self.lab.tick(10001)

    def test_learned_cue_baseline_on_fresh_episodes(self):
        results = evaluate(7, 12)["scores"]
        self.assertEqual(results["learned"]["all_eight"], 12)
        self.assertLess(results["identity"]["complete"], results["learned"]["complete"])
        self.assertLess(results["random"]["complete"], results["learned"]["complete"])


if __name__ == "__main__":
    unittest.main()
