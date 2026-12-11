"""Persistent follow-up review lifecycle, independent of model availability and wall clock."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from services.mind.deliberation import LocalThoughtModel, build_context, read_proposal
from services.mind.model import NoteDraft, ThoughtDraft
from services.mind.runtime import MindRuntime
from services.mind.store import MindStore


class FollowupAgendaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.now = 3000.
        self.store = MindStore(self.home / 'mind.sqlite', clock=lambda: self.now)

    def seed(self, kind='commitment'):
        source = self.store.append_event('desktop.dialogue', 'test:1', 'dialogue.delivered', '後で予定を確認したい。')
        self.assertTrue(self.store.commit(self.store.snapshot(), ThoughtDraft(
            note=NoteDraft(text='予定の確認を忘れないようにしたい。', kind=kind, links=[source]), revisit_after=60)))
        return self.store.snapshot().focus

    def test_keep_restart_and_close_without_claiming_completion(self):
        note = self.seed()
        self.assertEqual(self.store.snapshot().open_followups, [note])
        self.now += 60
        snap = self.store.snapshot()
        self.assertEqual(snap.revisit, note)
        context = build_context(snap, self.now, {})
        self.assertIn(context.request['revisit'], context.request['open_followups'])
        draft = read_proposal({'revisit_action': 'keep', 'revisit_after': 30}, context)
        self.assertTrue(self.store.commit(context.snapshot, draft))
        self.store = MindStore(self.home / 'mind.sqlite', clock=lambda: self.now)
        self.assertEqual(self.store.snapshot().open_followups, [note])
        self.assertEqual(self.store.snapshot().next_wake, self.now + 300)
        self.now += 300
        self.assertEqual(self.store.snapshot().revisit, note)
        self.assertTrue(self.store.commit(self.store.snapshot(), ThoughtDraft(revisit_action='close')))
        self.assertEqual(self.store.snapshot().open_followups, [])
        self.assertEqual(len(self.store.snapshot().notes), 1)

    def test_cannot_keep_non_due_or_non_followup(self):
        self.seed('hypothesis')
        with self.assertRaises(ValueError):
            self.store.commit(self.store.snapshot(), ThoughtDraft(revisit_action='keep'))
        self.now += 60
        with self.assertRaises(ValueError):
            self.store.commit(self.store.snapshot(), ThoughtDraft(revisit_action='keep'))

    def test_retraction_invalidates_followup_even_during_review(self):
        self.seed()
        self.now += 60
        snap = self.store.snapshot()
        self.store.revoke('desktop.dialogue', 'test:1')
        self.assertFalse(self.store.commit(snap, ThoughtDraft(revisit_action='keep')))
        self.assertEqual(self.store.snapshot().open_followups, [])

    def test_runtime_recovers_due_commitment_no_new_user_input(self):
        async def exercise():
            requests = []
            async def provider(req):
                requests.append(req)
                if req['revisit'] in req['open_followups']:
                    return {'revisit_action': 'keep', 'revisit_after': 900}
                return {'note': None, 'revisit_after': 900}
            note = self.seed()
            self.now += 60
            runtime = MindRuntime(self.home, provider=provider, clock=lambda: self.now, min_interval=0)
            with patch("services.mind.runtime.role_background", return_value=("test", "アンジェラ")):
                self.assertTrue(await runtime.start(background=False))
            try:
                self.assertTrue(await runtime.step())
                self.assertEqual(runtime.store.snapshot().open_followups, [note])
                self.assertEqual(runtime.store.snapshot().next_wake, self.now + 900)
                self.assertFalse(await runtime.step())
                self.assertEqual(len(requests), 1)
            finally:
                await runtime.close()
        asyncio.run(exercise())

    def test_spurious_keep_on_non_due_wake_preserves_future_followup(self):
        class Decoder:
            async def complete_local_text(self, messages, schema, max_tokens):
                return {"note": None, "revisit_after": 900, "revisit_action": "keep"}

        async def exercise():
            note = self.seed()
            runtime = MindRuntime(self.home, provider=LocalThoughtModel(Decoder()),
                                  clock=lambda: self.now, min_interval=0)
            with patch("services.mind.runtime.role_background", return_value=("test", "アンジェラ")):
                self.assertTrue(await runtime.start(background=False))
            try:
                self.assertTrue(await runtime.step())
                self.assertEqual(runtime.last_outcome, "quiet")
                snapshot = runtime.store.snapshot()
                self.assertEqual(snapshot.open_followups, [note])
                self.assertEqual(snapshot.next_wake, self.now + 60)
            finally:
                await runtime.close()

        asyncio.run(exercise())
