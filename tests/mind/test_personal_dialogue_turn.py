"""Model transport independence and state transitions of the personal dialogue loop."""
import unittest
from unittest.mock import AsyncMock, Mock

from services.core.personal_dialogue_turn import (
    DialogueRead, PersonalDialogueTurn, ReadIntent, ReadDecision, ReadOutcome, DialogueAnswer,
)


class PersonalDialogueTurnTests(unittest.IsolatedAsyncioTestCase):
    async def test_core_drives_observations_and_final_reply_without_wire_protocol(self):
        state = PersonalDialogueTurn((DialogueRead.PUBLIC_NAME, DialogueRead.MEMORY))
        first = ReadIntent("m1", DialogueRead.MEMORY, '{"query":"prior preferences"}')
        second = ReadIntent("m2", DialogueRead.MEMORY, '{"query":"latest correction"}')
        provider = Mock()
        provider.decide = AsyncMock(side_effect=[
            ReadDecision(first, ""), ReadDecision(second, ""), DialogueAnswer("I remember."),
        ])
        memory = AsyncMock(side_effect=[{"status":"empty"}, {"status":"ok","evidence":"test"}])
        public = AsyncMock()
        receipts = []
        answer = await state.run(provider, read_memory=memory, read_public_name=public,
                                 on_observation=lambda name, status: receipts.append((name,status)))
        self.assertEqual(answer, "I remember.")
        self.assertTrue(state.finished)
        public.assert_not_awaited()
        self.assertEqual([c.args[0] for c in provider.decide.await_args_list],
                         [(DialogueRead.PUBLIC_NAME, DialogueRead.MEMORY),
                          (DialogueRead.PUBLIC_NAME, DialogueRead.MEMORY),
                          (DialogueRead.PUBLIC_NAME, DialogueRead.MEMORY)])
        self.assertEqual([c.kwargs["allow_read"] for c in provider.decide.await_args_list],
                         [True, True, True])
        self.assertEqual([c.args[0].intent for c in provider.observe.call_args_list], [first,second])
        self.assertEqual(receipts, [(DialogueRead.MEMORY.value,"empty"),(DialogueRead.MEMORY.value,"ok")])

    def test_pending_observation_must_match_and_completion_is_terminal(self):
        state = PersonalDialogueTurn((DialogueRead.PUBLIC_NAME,))
        action = ReadIntent("read1", DialogueRead.PUBLIC_NAME, '{"term":"book"}')
        state.accept(action)
        with self.assertRaises(ValueError):
            state.complete()
        with self.assertRaises(ValueError):
            state.observe(ReadOutcome(ReadIntent("read2", DialogueRead.PUBLIC_NAME, "{}"), {"status":"ok"}))
        state.observe(ReadOutcome(action, {"status":"ok"}))
        self.assertEqual(state.available, (DialogueRead.PUBLIC_NAME,))
        action2 = ReadIntent("read2", DialogueRead.PUBLIC_NAME, '{"term":"book plot"}')
        state.accept(action2)
        state.observe(ReadOutcome(action2, {"status":"ok"}))
        self.assertEqual(state.available, ())
        state.complete()
        with self.assertRaises(ValueError):
            state.accept(action)

    async def test_direct_answer_does_not_enter_read_handlers(self):
        state = PersonalDialogueTurn((DialogueRead.MEMORY,))
        provider = Mock(decide=AsyncMock(return_value=DialogueAnswer("Hello.")))
        memory, public = AsyncMock(), AsyncMock()
        self.assertEqual(await state.run(provider, read_memory=memory, read_public_name=public), "Hello.")
        memory.assert_not_awaited()
        public.assert_not_awaited()
        self.assertEqual(state.outcomes, [])
