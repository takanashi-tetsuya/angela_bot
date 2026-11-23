"""Offline durable delivery tests: real coordinator, SQLite, journal and callbacks.

Only external model transport is replaced with deterministic text. Filesystem
failures use a real non-directory path rather than mocking persistence.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
import unittest

from services.core.chatbot.chat_service import ConversationCoordinator
from services.core.chatbot.delivery import DeliveryLedger, write_exchange
from services.core.chatbot.dispatch import DebouncedDispatcher
from services.core.chatbot.event_dedup import EventClaim, PersistentEventDeduplicator
from services.core.chatbot.runtime import AdapterRuntime
from services.core.chatbot.llm.user_settings import UserModelSettingsStore
from packages.protocol.contracts.identity import PlatformIdentity
from packages.plugins.memory.system import MemorySystem, MemorySystemConfig
from services.core.chatbot.conversation import ConversationJournal, ConversationSessionBuffer


class OfflineEngine:
    def __init__(self):
        self.calls = 0
        self.text = 'Delivered answer.'

    async def generate_response(self, **kwargs):
        self.calls += 1
        return self.text


class DeliveryPersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.identity = PlatformIdentity('test', 'alice')
        self.claim = EventClaim('test', 'account', 'event1')
        self.memory = MemorySystem(MemorySystemConfig(
            self.root, self.root / 'knowledge.sqlite', self.root / 'public.sqlite',
            self.root / 'users',
        ))
        await self.memory.initialize()
        self.addAsyncCleanup(self.memory.close)
        self.engine = OfflineEngine()
        self.sent = []
        self.runtime = self.make_runtime()

    def make_runtime(self):
        journal = ConversationJournal(self.root / 'journal', batch_exchanges=1)
        coordinator = ConversationCoordinator(
            chat_engine=self.engine, memory_system=self.memory,
            system_prompt_factory=lambda context: context,
            sessions=ConversationSessionBuffer(), journal=journal,
        )
        runtime = AdapterRuntime(
            memory=self.memory, journal=journal, ingestion_worker=None, growth_worker=None,
            model_settings_store=UserModelSettingsStore(self.root / 'settings.json'),
            coordinator=coordinator, vision_engine=self.engine,
            semaphore=asyncio.Semaphore(1),
            event_deduplicator=PersistentEventDeduplicator(self.root / 'events.sqlite'),
            delivery_ledger=DeliveryLedger(self.root / 'delivery.sqlite'),
        )
        self.addCleanup(runtime.event_deduplicator.close)
        return runtime

    async def asyncTearDown(self):
        self.runtime.delivery_ledger.close()

    async def send(self, text):
        self.sent.append(text)

    async def process(self, **kwargs):
        return await self.runtime.process_message(
            identity=self.identity, conversation_key='room', text='hello',
            send_text=kwargs.pop('send_text', self.send), event_claims=[self.claim], **kwargs,
        )

    def row(self):
        return self.runtime.delivery_ledger.find([self.claim])

    def restart(self):
        self.runtime.delivery_ledger.close()
        self.runtime = self.make_runtime()

    def break_journal(self):
        blocked = self.root / 'blocked'
        blocked.write_text('not a directory')
        self.runtime.journal.root = blocked

    async def test_commit_failure_after_sends_returns_success_and_restarts_without_resend(self):
        self.break_journal()
        self.assertTrue(await self.process())
        self.assertEqual('delivered', self.row()['state'])
        self.assertEqual(['Delivered answer.'], self.sent)
        self.assertEqual(1, self.engine.calls)
        self.assertTrue(await self.process())
        self.assertEqual(1, len(self.sent))
        self.restart()
        await self.runtime.retry_delivery_commits()
        self.assertEqual('committed', self.row()['state'])
        self.assertTrue(await self.process())
        self.assertEqual(1, self.engine.calls)
        self.assertEqual(1, len(self.sent))
        files = list((self.root / 'journal').rglob('*.ready.txt'))
        self.assertEqual(1, len(files))
        self.assertIn('Delivered answer.', files[0].read_text())
        self.assertEqual(2, len(self.runtime.coordinator.sessions.get('room')))
        self.assertEqual(0o600, (self.root / 'delivery.sqlite').stat().st_mode & 0o777)

    async def test_partial_send_failure_stays_uncertain_after_restart(self):
        self.engine.text = 'First.\n\nSecond.'
        async def partial(text):
            self.sent.append(text)
            if len(self.sent) == 2:
                raise ConnectionError('acknowledgement lost')
        self.assertFalse(await self.process(send_text=partial))
        self.assertEqual('delivery_uncertain', self.row()['state'])
        self.restart()
        self.assertFalse(await self.process())
        self.assertEqual(2, len(self.sent))
        self.assertEqual(1, self.engine.calls)
        self.assertFalse(list((self.root / 'journal').rglob('*.ready.txt')))

    async def test_crash_during_sending_is_not_replayed(self):
        payload = DeliveryLedger.payload(self.identity, 'room', 'hello', 'known answer', commit=True)
        row = self.runtime.delivery_ledger.prepare(payload, [self.claim])
        self.runtime.delivery_ledger.transition(row['id'], 'prepared', 'sending')
        self.restart()
        self.assertFalse(await self.process())
        self.assertEqual('delivery_uncertain', self.row()['state'])
        self.assertEqual([], self.sent)
        self.assertEqual(0, self.engine.calls)

    async def test_prepared_payload_resumes_without_generation(self):
        payload = DeliveryLedger.payload(self.identity, 'room', 'hello', 'saved answer', commit=True)
        self.runtime.delivery_ledger.prepare(payload, [self.claim])
        self.restart()
        self.assertTrue(await self.process())
        self.assertEqual(['saved answer'], self.sent)
        self.assertEqual(0, self.engine.calls)

    async def test_journal_written_before_commit_marker_is_idempotent(self):
        payload = DeliveryLedger.payload(self.identity, 'room', 'hello', 'saved answer', commit=True)
        ledger = self.runtime.delivery_ledger
        row = ledger.prepare(payload, [self.claim])
        ledger.transition(row['id'], 'prepared', 'sending')
        ledger.transition(row['id'], 'sending', 'delivered')
        write_exchange(self.runtime.journal.root, row['id'], payload)
        self.restart()
        await self.runtime.retry_delivery_commits()
        await self.runtime.retry_delivery_commits()
        self.assertEqual('committed', self.row()['state'])
        self.assertEqual(1, len(list(self.runtime.journal.root.rglob('*.ready.txt'))))
        self.assertEqual([], self.sent)
        self.assertEqual(0, self.engine.calls)

    async def test_dispatch_claims_survive_dedup_completion_and_dont_absorb_new_event(self):
        dispatcher = DebouncedDispatcher(self.runtime, wait_seconds=0)
        args = dict(conversation_key='room', identity=self.identity, text='hello',
                    send_text=self.send, event_scope='account')
        dispatcher.submit(**args, event_id='event1')
        await asyncio.gather(*list(dispatcher._tasks.values()))
        self.assertEqual('committed', self.row()['state'])
        dispatcher.submit(**args, event_id='event1')
        dispatcher.submit(**args, event_id='event2')
        await asyncio.gather(*list(dispatcher._recoveries), *list(dispatcher._tasks.values()))
        self.assertEqual(2, len(self.sent))
        self.assertEqual(2, self.engine.calls)
        await dispatcher.close()

    async def test_exclusive_owner_and_payload_only_allowlist(self):
        with self.assertRaises(BlockingIOError):
            DeliveryLedger(self.root / 'delivery.sqlite')
        self.assertTrue(await self.process())
        payload = json.loads(self.row()['payload'])
        self.assertEqual({'version', 'identity', 'conversation_key', 'user_text',
                          'source_user_text', 'reply_text', 'commit'}, set(payload))
        self.assertEqual(payload['user_text'], payload['source_user_text'])
        self.assertNotIn('api_key', self.row()['payload'])

    async def test_cancelled_send_is_uncertain(self):
        async def cancel(text):
            raise asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.process(send_text=cancel)
        self.assertEqual('delivery_uncertain', self.row()['state'])
        self.assertFalse(await self.process())

    async def test_commit_marker_failure_does_not_duplicate_journal_or_session(self):
        ledger = self.runtime.delivery_ledger
        ledger.db.execute("""CREATE TRIGGER reject_commit BEFORE UPDATE ON delivery
            WHEN NEW.state='committed' BEGIN SELECT RAISE(FAIL, 'disk write denied'); END""")
        self.assertTrue(await self.process())
        self.assertEqual('delivered', self.row()['state'])
        self.assertEqual(2, len(self.runtime.coordinator.sessions.get('room')))
        self.assertTrue(await self.process())
        self.assertEqual(1, len(self.sent))
        self.assertEqual(1, self.engine.calls)
        ledger.db.execute('DROP TRIGGER reject_commit')
        await self.runtime.retry_delivery_commits()
        self.assertEqual('committed', self.row()['state'])
        self.assertEqual(2, len(self.runtime.coordinator.sessions.get('room')))
        self.assertEqual(1, len(list(self.runtime.journal.root.rglob('*.ready.txt'))))

    async def test_debounced_batch_member_replay_uses_original_whole_reply(self):
        dispatcher = DebouncedDispatcher(self.runtime, wait_seconds=0)
        args = dict(conversation_key='room', identity=self.identity,
                    send_text=self.send, event_scope='account')
        dispatcher.submit(**args, event_id='event1', text='first')
        dispatcher.submit(**args, event_id='event2', text='second')
        await asyncio.gather(*list(dispatcher._tasks.values()))
        other = EventClaim('test', 'account', 'event2')
        self.assertEqual(self.row()['id'], self.runtime.delivery_ledger.find([other])['id'])
        self.assertEqual('first\nsecond', json.loads(self.row()['payload'])['user_text'])
        self.restart()
        await self.runtime.process_message(identity=self.identity, conversation_key='room',
            text='second', send_text=self.send, event_claims=[other])
        self.assertEqual(1, len(self.sent))
        self.assertEqual(1, self.engine.calls)
        await dispatcher.close()
