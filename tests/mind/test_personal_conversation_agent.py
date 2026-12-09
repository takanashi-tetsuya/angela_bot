import unittest

from services.core.personal_conversation_agent import TurnLifecycle


class TurnLifecycleTests(unittest.TestCase):
    def test_projection_is_immutable_and_ordered(self):
        first = TurnLifecycle()
        second = first.advance("recalled")
        self.assertEqual(first.phases, ("admitted",))
        self.assertEqual(second.events, [{"sequence": 0, "phase": "admitted"},
                                         {"sequence": 1, "phase": "recalled"}])
        copy = second.events
        copy[0]["phase"] = "changed"
        self.assertEqual(second.events[0]["phase"], "admitted")
        with self.assertRaises(ValueError):
            second.advance("reply_ready")
        for phase in ("prepared", "generated", "reviewed", "reply_ready"):
            second = second.advance(phase)
        with self.assertRaises(ValueError):
            second.advance("reply_ready")
