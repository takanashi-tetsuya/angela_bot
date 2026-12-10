"""Existing task and thought state projects into one owner-facing agenda."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from packages.protocol.contracts.identity import PlatformIdentity
from packages.protocol.contracts.personal_owner import PersonalOwner, DESKTOP_SESSION
from services.core.foreground_admission import foreground_admission
from services.mind.model import NoteDraft, ThoughtDraft
from services.mind.personal_agenda import local_entries
from services.mind.scheduled_work import ScheduledWork
from services.mind.store import MindStore
from services.mind.task_facade import authorized_dispatch


class AgendaTests(unittest.IsolatedAsyncioTestCase):
    async def test_same_owner_views_and_dismiss_without_completion_claim(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, now = Path(tmp), 1000.
            work = ScheduledWork(root / "scheduled.sqlite", clock=lambda: now)
            store = MindStore(root / "mind.sqlite", clock=lambda: now)
            ident = work.add("Study algebra", 300)
            source = store.append_event("desktop.dialogue", "test:1", "dialogue.delivered",
                                        "A private conversation.", audience="local")
            self.assertTrue(store.commit(store.snapshot(), ThoughtDraft(
                note=NoteDraft(text="Private question", kind="question", links=[source]), revisit_after=60)))
            note = store.snapshot().focus
            agenda = local_entries(work, store, include_local_notes=True)
            self.assertEqual([(row.origin, row.id) for row in agenda],
                             [("owner", "local:" + ident), ("self", "thought:" + note)])
            owner = PersonalOwner("42")
            runtime = SimpleNamespace(work=work, store=store, active=True, wake=Mock(), clock=lambda: now)
            life = SimpleNamespace(runtime=runtime, allows=owner.allows)
            ipc = AsyncMock(return_value=[])
            local = await authorized_dispatch(life, PlatformIdentity("desktop","local"), DESKTOP_SESSION, "/goals list", call=ipc)
            remote = await authorized_dispatch(life, PlatformIdentity("telegram","42"), owner.telegram_session, "/goals list", call=ipc)
            self.assertIn("Private question", local)
            self.assertNotIn("Private question", remote)
            self.assertIn("[Private reflection]", remote)
            self.assertIn("thought:" + note, remote)
            local_detail = await authorized_dispatch(life, PlatformIdentity("desktop","local"), DESKTOP_SESSION,
                                                       "/goals show thought:" + note, call=ipc)
            remote_detail = await authorized_dispatch(life, PlatformIdentity("telegram","42"), owner.telegram_session,
                                                        "/goals show thought:" + note, call=ipc)
            self.assertIn("Private question", local_detail)
            self.assertNotIn("Private question", remote_detail)
            self.assertIn("[Private reflection]", remote_detail)
            self.assertIn("not a verified completed task", remote_detail)
            bad = await authorized_dispatch(life, PlatformIdentity("telegram","43"), "telegram:43:root:43", "/goals cancel thought:" + note, call=ipc)
            self.assertIn("管理できない", bad)
            before = store.snapshot()
            result = await authorized_dispatch(life, PlatformIdentity("telegram","42"), owner.telegram_session,
                                                "/goals cancel thought:" + note, call=ipc)
            self.assertIn("source note remains", result)
            self.assertFalse(store.commit(before, ThoughtDraft()))
            self.assertEqual(store.open_followup_records(), ())
            self.assertEqual(len(MindStore(root / "mind.sqlite").open_followup_records()), 0)
            self.assertTrue(any(n.id == note for n in store.snapshot().notes))
            self.assertIn("not found", await authorized_dispatch(life, PlatformIdentity("desktop","local"), DESKTOP_SESSION,
                                                                    "/goals show thought:" + note, call=ipc))
            self.assertEqual(work.list()[0]["status"], "active")

    def test_foreground_lifecycle_is_owner_only_and_released_on_error(self):
        owner = PersonalOwner("42")
        runtime = SimpleNamespace(enter_foreground=Mock(), leave_foreground=Mock())
        life = SimpleNamespace(runtime=runtime, allows=owner.allows)
        with self.assertRaises(RuntimeError):
            with foreground_admission(life, PlatformIdentity("desktop","local"), DESKTOP_SESSION):
                runtime.enter_foreground.assert_called_once()
                raise RuntimeError("cancelled")
        runtime.leave_foreground.assert_called_once_with(runtime.enter_foreground.call_args.args[0])
        with foreground_admission(life, PlatformIdentity("telegram","43"), "telegram:43:root:43"):
            pass
        self.assertEqual(runtime.enter_foreground.call_count, 1)

    def test_bound_session_is_private_even_without_persistence(self):
        from services.core.chatbot.conversation import ConversationSessionBuffer
        owner = PersonalOwner("42")
        sessions = ConversationSessionBuffer(personal_owner=owner)
        local = PlatformIdentity("desktop", "local")
        other = PlatformIdentity("telegram", "43")
        sessions.add_delivered_exchange(local, DESKTOP_SESSION, "Question", "Reply",
                                        user_id="source", reply_id="reply")
        self.assertEqual(len(sessions.get_for(local, DESKTOP_SESSION)), 2)
        self.assertEqual(sessions.get_for(other, owner.telegram_session), [])
        with self.assertRaises(PermissionError):
            sessions.add_delivered_exchange(other, owner.telegram_session, "Other", "Other",
                                            user_id="wrong", reply_id="wrong-reply")
        sessions.forget_exchange(owner.telegram_session, "source", identity=other)
        self.assertEqual(len(sessions.get_for(local, DESKTOP_SESSION)), 2)
        self.assertEqual(sessions.clear(owner.telegram_session, identity=other), 0)

    async def test_personal_session_records_actual_transport_not_model_claim(self):
        from services.core.personal_session_state import PersonalSessionState
        state = PersonalSessionState(clock=lambda: 1.)
        sender = AsyncMock()
        with state.admission(allowed=True, send=sender) as (send, settle):
            self.assertEqual(state.snapshot()[1], 1)
            await send("reply")
            settle(True)
        self.assertEqual(state.snapshot()[1], 0)
        self.assertEqual([e.phase for e in state.snapshot()[0]], ["admitted", "transport_ack", "handled"])
        with state.admission(allowed=True, send=sender) as (send, settle):
            settle(False)
        self.assertEqual(state.snapshot()[0][-1].phase, "unconfirmed")
        with state.admission(allowed=False, send=sender) as (send, settle):
            await send("unauthorized")
            settle(True)
        self.assertEqual(state.snapshot()[0][-1].phase, "unconfirmed")
        self.assertNotIn("reply", repr(state.snapshot()))

    async def test_verified_surfaces_share_recovery_order(self):
        import json
        from types import SimpleNamespace as NS
        from services.core.chatbot.runtime import AdapterRuntime
        from packages.protocol.contracts.personal_owner import PersonalOwner, DESKTOP_SESSION
        from services.core.chatbot.conversation import ConversationSessionBuffer
        owner = PersonalOwner("42")
        local = PlatformIdentity("desktop", "local")
        telegram = PlatformIdentity("telegram", "42")
        other = PlatformIdentity("telegram", "43")
        sessions = ConversationSessionBuffer(personal_owner=owner)
        runtime = AdapterRuntime.__new__(AdapterRuntime)
        runtime.coordinator = NS(sessions=sessions, role_state_store=object())
        runtime._role_state_locks = {}
        def row(identity, key, identifier):
            return {"id": identifier, "payload": json.dumps({"identity": {
                "platform": identity.platform, "platform_user_id": identity.platform_user_id},
                "conversation_key": key})}
        rows = [row(local, DESKTOP_SESSION, "desktop"), row(telegram, owner.telegram_session, "telegram"),
                row(other, owner.telegram_session, "other")]
        runtime.delivery_ledger = NS(pending_commits=lambda: rows)
        from unittest.mock import Mock, patch, PropertyMock
        outbox = NS(commit=AsyncMock(), retry_mind_handoffs=Mock())
        with patch.object(AdapterRuntime, "outbox", new_callable=PropertyMock, return_value=outbox):
            key = runtime._turn_owner_key(local, DESKTOP_SESSION)
            self.assertEqual(key, runtime._turn_owner_key(telegram, owner.telegram_session))
            self.assertNotEqual(key, runtime._turn_owner_key(other, owner.telegram_session))
            async with runtime._role_state_lock(key):
                await runtime._retry_delivery_commits(identity_key=key, role_lock_held=True)
            self.assertEqual([c.args[0]["id"] for c in outbox.commit.await_args_list], ["desktop","telegram"])
