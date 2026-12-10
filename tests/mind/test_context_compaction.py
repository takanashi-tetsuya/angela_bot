import asyncio
import os
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from packages.protocol.contracts.identity import PlatformIdentity
from packages.protocol.contracts.personal_owner import PersonalOwner
from services.core.chatbot.context_compaction import compact_history, context_cost, invalidate
from services.core.chatbot.conversation import ChatTurn, ConversationSessionBuffer
from services.core.chatbot.llm.engine import GenerationText
from tests.mind.test_native_public_tool import config


class ContextCompactionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.owner=PersonalOwner("123")
        self.identity=PlatformIdentity("telegram","123")
        self.session=self.owner.telegram_session
        self.engine=NS(configs=[config()],generate_response=AsyncMock(
            return_value=GenerationText("Earlier user discussed astronomy; unresolved question.",finish_reason="stop")))
        self.host=NS(chat_engine=self.engine,sessions=ConversationSessionBuffer(personal_owner=self.owner))
        self.request=NS(identity=self.identity,session_key=self.session,character_life=self.owner,
                        public_group_context="",web=None,voice_turn=False,source_text="latest",text="latest")
        self.old=[ChatTurn(role,"旧い対話"*40) for _ in range(14) for role in ("user","assistant")]
        self.latest=ChatTurn("user","latest")
        self.supplement=ChatTurn("user","current retrieved evidence")
        self.turn=NS(request=self.request,messages=[*self.old,self.latest],timings={})
        self.opts={"messages":[*self.old,self.supplement,self.latest],"system_prompt":"persona"}
        self.env=patch.dict(os.environ,{"ANGELA_CONTEXT_TOKENS":"4096","ANGELA_COMPACT_AT":".70"})
        self.env.start()
        self.addCleanup(self.env.stop)

    async def test_compacts_reuses_and_preserves_latest_plus_evidence(self):
        before=context_cost(self.opts["system_prompt"],self.opts["messages"])
        await compact_history(self.host,self.turn,self.engine,self.opts)
        self.assertLess(context_cost(self.opts["system_prompt"],self.opts["messages"]),before)
        self.assertIn("OLDER DIALOGUE SUMMARY",self.opts["messages"][0].content)
        self.assertEqual(self.opts["messages"][-2:], [self.supplement,self.latest])
        self.assertEqual(self.turn.messages,[*self.old,self.latest])
        self.assertEqual(self.engine.generate_response.await_count,1)
        self.opts["messages"]=[*self.old,self.supplement,self.latest]
        await compact_history(self.host,self.turn,self.engine,self.opts)
        self.assertEqual(self.engine.generate_response.await_count,1)
        invalidate(self.host,self.identity,self.session)
        self.assertIsNone(self.host.sessions.derived_context(self.identity,self.session).summary)

    async def test_below_threshold_is_not_summarized(self):
        self.turn.messages=[self.latest]
        self.opts["messages"]=[self.latest]
        await compact_history(self.host,self.turn,self.engine,self.opts)
        self.engine.generate_response.assert_not_awaited()
        self.assertEqual(self.opts["messages"],[self.latest])

    async def test_failure_preserves_originals_not_false_summary(self):
        self.engine.generate_response.side_effect=TimeoutError()
        await compact_history(self.host,self.turn,self.engine,self.opts)
        self.assertIn("omitted",self.opts["messages"][0].content)
        self.assertIsNone(self.host.sessions.derived_context(self.identity,self.session).summary)
        self.assertEqual(self.turn.messages,[*self.old,self.latest])

    async def test_owner_scope_and_invalidation(self):
        self.request.identity=PlatformIdentity("telegram","999")
        await compact_history(self.host,self.turn,self.engine,self.opts)
        self.engine.generate_response.assert_not_awaited()
        self.request.identity=self.identity
        await compact_history(self.host,self.turn,self.engine,self.opts)
        self.turn.messages=[*self.old[2:],self.latest]
        self.opts["messages"]=[*self.old[2:],self.supplement,self.latest]
        await compact_history(self.host,self.turn,self.engine,self.opts)
        self.assertEqual(self.engine.generate_response.await_count,2)

    async def test_clear_during_summary_does_not_restore_derived_state(self):
        async def clear_while_waiting(**kwargs):
            self.host.sessions.clear(self.session, identity=self.identity)
            return GenerationText("Stale conversation", finish_reason="stop")
        self.engine.generate_response.side_effect = clear_while_waiting
        with self.assertRaises(asyncio.CancelledError):
            await compact_history(self.host,self.turn,self.engine,self.opts)
        self.assertIsNone(self.host.sessions.derived_context(self.identity,self.session).summary)
        self.assertEqual(self.opts["messages"],[*self.old,self.supplement,self.latest])
