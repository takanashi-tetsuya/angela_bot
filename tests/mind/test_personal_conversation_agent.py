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


class AdmissionLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_admissions_do_not_mix_or_append_after_settlement(self):
        import asyncio
        from unittest.mock import AsyncMock
        from services.core.personal_session_state import PersonalSessionState, observe_generation_phase

        state = PersonalSessionState()
        both_started = asyncio.Event()
        delayed = asyncio.Event()
        entered = 0

        async def run(phase, allowed):
            nonlocal entered
            with state.admission(allowed=allowed, send=AsyncMock()) as (send, settle):
                entered += 1
                if entered == 3:
                    both_started.set()
                await both_started.wait()
                observe_generation_phase(phase)
                async def late():
                    await delayed.wait()
                    observe_generation_phase("late")
                late_task = asyncio.create_task(late())
                await send("private content")
                settle(True)
            return late_task

        tasks = await asyncio.gather(run("recalled", True), run("prepared", True),
                                     run("unauthorized", False))
        delayed.set()
        await asyncio.gather(*tasks)
        events, active = state.snapshot()
        self.assertEqual(active, 0)
        sequences = {}
        for event in events:
            sequences.setdefault(event.turn_id, []).append(event.phase)
        self.assertCountEqual(list(sequences.values()), [
            ["admitted", "recalled", "transport_ack", "handled"],
            ["admitted", "prepared", "transport_ack", "handled"]])

    async def test_cancelled_turn_has_no_acknowledgement(self):
        import asyncio
        from unittest.mock import AsyncMock
        from services.core.personal_session_state import PersonalSessionState, observe_generation_phase
        state = PersonalSessionState()
        with self.assertRaises(asyncio.CancelledError):
            with state.admission(allowed=True, send=AsyncMock()):
                observe_generation_phase("recalled")
                raise asyncio.CancelledError()
        self.assertEqual([event.phase for event in state.snapshot()[0]],
                         ["admitted", "recalled", "cancelled"])
        self.assertEqual(state.snapshot()[1], 0)
