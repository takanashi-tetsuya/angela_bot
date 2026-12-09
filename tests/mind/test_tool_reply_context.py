"""Only model-narrated utility replies enter working context after delivery."""
import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from packages.protocol.contracts.identity import PlatformIdentity
from services.core.chatbot import host_diagnostics as diag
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
        evidence = "Tool: gpu_usage\nStatus: success\nFixture GPU, 24576 MiB, 22000 MiB"
        with tempfile.TemporaryDirectory() as tmp:
            ledger = DeliveryLedger(Path(tmp) / "delivery.sqlite")
            runtime = AdapterRuntime(memory=SimpleNamespace(), journal=None,
                model_settings_store=None, coordinator=coordinator, vision_engine=None,
                semaphore=asyncio.Semaphore(1), event_deduplicator=None, delivery_ledger=ledger)
            try:
                with patch.dict(os.environ, {"ANGELA_HOST_DIAGNOSTICS": "1"}, clear=True), \
                        patch.object(diag, "_execute", return_value=diag.DiagnosticResult(True, evidence)), \
                        patch.object(diag, "_narrate", new=AsyncMock(return_value="確認したわ。")) as narrate:
                    self.assertTrue(await runtime.process_message(identity=owner, conversation_key=key, text="/diag gpu", send_text=sent))
                    narrate.assert_not_awaited()
                    self.assertEqual(sessions.get_for(owner, key), [])
                    self.assertTrue(await runtime.process_message(identity=owner, conversation_key=key, text="GPUのメモリ使用量を見て", send_text=sent))
                    narrate.assert_awaited_once()
                    turns = sessions.get_for(owner, key)
                    self.assertEqual([t.role for t in turns], ["user", "assistant"])
                    self.assertIn(evidence, turns[-1].content)
                    self.assertIn("確認したわ。", turns[-1].content)
                    narrate.side_effect = ValueError("model unavailable")
                    self.assertTrue(await runtime.process_message(identity=owner, conversation_key=key, text="GPUのメモリ使用量を見て", send_text=sent))
                    self.assertEqual(len(sessions.get_for(owner, key)), 2)
            finally:
                ledger.close()
