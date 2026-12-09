"""Only model-narrated utility replies enter working context after delivery."""
import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from packages.protocol.contracts.identity import PlatformIdentity
from services.core.chatbot import environment_status as env_status
from services.core.chatbot.conversation import ConversationSessionBuffer
from services.core.chatbot.delivery import DeliveryLedger
from services.core.chatbot.runtime import AdapterRuntime


class ToolReplyContextTests(unittest.IsolatedAsyncioTestCase):
    async def test_raw_and_narrated_routes(self):
        owner = PlatformIdentity("desktop", "local")
        key = "desktop:local:session:default"
        sessions = ConversationSessionBuffer()
        coordinator = SimpleNamespace(sessions=sessions, role_state_store=None)
        sent = AsyncMock()
        with tempfile.TemporaryDirectory() as tmp:
            ledger = DeliveryLedger(Path(tmp) / "delivery.sqlite")
            runtime = AdapterRuntime(memory=SimpleNamespace(), journal=None,
                model_settings_store=None, coordinator=coordinator, vision_engine=None,
                semaphore=asyncio.Semaphore(1), event_deduplicator=None, delivery_ledger=ledger)
            try:
                with patch.dict(os.environ, {"ANGELA_TIMEZONE": "Asia/Tokyo"}, clear=True), \
                        patch.object(env_status, "_narrate", new=AsyncMock(return_value="今の時刻を確認したわ。")) as narrate:
                    self.assertTrue(await runtime.process_message(identity=owner, conversation_key=key, text="/time", send_text=sent))
                    narrate.assert_not_awaited()
                    self.assertEqual(sessions.get_for(owner, key), [])

                    self.assertTrue(await runtime.process_message(identity=owner, conversation_key=key, text="今何時？", send_text=sent))
                    narrate.assert_awaited_once()
                    turns = sessions.get_for(owner, key)
                    self.assertEqual([t.role for t in turns], ["user", "assistant"])
                    self.assertIn("今の時刻を確認したわ。", turns[-1].content)

                    narrate.side_effect = ValueError("model unavailable")
                    self.assertTrue(await runtime.process_message(identity=owner, conversation_key=key, text="今何時？", send_text=sent))
                    self.assertEqual(len(sessions.get_for(owner, key)), 2)
            finally:
                ledger.close()


if __name__ == "__main__":
    unittest.main()
