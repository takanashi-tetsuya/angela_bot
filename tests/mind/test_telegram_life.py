import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from datetime import datetime
from zoneinfo import ZoneInfo

from packages.protocol.contracts.identity import PlatformIdentity
from dataclasses import dataclass

@dataclass(frozen=True)
class PrivateRoom:
    bot_id: int
    user_id: int
    thread_id: int = 0
from services.core.chatbot.reply_language import looks_like_japanese
from services.core.chatbot.telegram_life import TelegramCharacterLife
from services.mind.runtime import MindRuntime


class TelegramLifeTests(unittest.TestCase):
    def test_language_mixing_examples(self):
        for text in ("学問の field を選ぶの。", "urchina での生活はどう？",
                     "学費、之类的。", "哪の作品ですか？"):
            self.assertFalse(looks_like_japanese(text), text)
        for text in ("学問の分野を考えよう。", "GPUの温度を確認したわ。",
                     "「field」は英語の単語よ。", "Pythonで試してみる？"):
            self.assertTrue(looks_like_japanese(text), text)

    def test_idle_tick_and_private_delivery(self):
        async def scenario(home):
            now = datetime(2026, 12, 7, 12, tzinfo=ZoneInfo("Asia/Tokyo")).timestamp()
            async def choose(data):
                source = next(s for s in data["sources"] if s["evidence_type"] == "user_report")
                return {"note":{"text":"星座には面白い名前が多いわね。",
                                 "links":[source["id"]],
                                 "utterance":"ねえ、好きな星座はある？"}}
            mind = MindRuntime(home, owner="telegram:42", provider=choose, clock=lambda: now)
            with patch("services.mind.runtime.role_background", return_value=("sample", "アンジェラ")):
                await mind.start(background=False)
            try:
                life = TelegramCharacterLife(mind, "42")
                identity = PlatformIdentity("telegram", "42")
                self.assertTrue(life.allows(identity, "telegram:42:root:42"))
                self.assertFalse(life.allows(identity, "telegram:42:9:42"))
                self.assertFalse(life.allows(PlatformIdentity("telegram","43"), "telegram:43:root:43"))
                self.assertFalse(life.allows(PlatformIdentity("desktop","local"), "desktop:local:session:default"))
                life.command(["off"])
                self.assertFalse(await mind.step())
                life.command(["on"])
                mind.store.append_event("desktop.dialogue", "stars", "dialogue.delivered",
                                        "星座が好きだよ。", audience="local")
                self.assertTrue(await mind.step())
                self.assertEqual(len(mind.store.snapshot().notes), 1)
                send = AsyncMock()
                async def deliver(room):
                    return await life.deliver_thought(room, can_send=lambda _: True,
                                                      busy=lambda _: False, send=send)
                self.assertFalse(await deliver(PrivateRoom(7, 43)))
                self.assertFalse(await deliver(PrivateRoom(7, 42, 3)))
                self.assertTrue(await deliver(PrivateRoom(7, 42)))
                self.assertFalse(await deliver(PrivateRoom(7, 42)))
                send.assert_awaited_once_with(PrivateRoom(7, 42), "ねえ、好きな星座はある？")
                self.assertFalse(life.writer_notes(identity, life.session))
                life.command(["off"])
                self.assertFalse(await mind.step())
            finally:
                await mind.close()
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"ANGELA_TELEGRAM_MIND_USER_ID":"42"}):
            asyncio.run(scenario(Path(temp)))

    def test_background_scheduler_without_input(self):
        async def scenario(home):
            observed = asyncio.Event()
            async def think(data):
                observed.set()
                return {"note": None, "revisit_after": 600.}
            mind = MindRuntime(home, owner="telegram:42", provider=think)
            with patch("services.mind.runtime.role_background", return_value=("sample", "アンジェラ")):
                await mind.start(background=False)
            try:
                life = TelegramCharacterLife(mind, "42")
                life.command(["on"])
                mind.start_background()
                await asyncio.wait_for(observed.wait(), timeout=2)
                for _ in range(20):
                    if mind.last_outcome == "quiet":
                        break
                    await asyncio.sleep(.01)
                self.assertEqual(mind.last_outcome, "quiet")
                self.assertEqual(mind.budget.decision_calls_today(mind.owner), 1)
            finally:
                await mind.close()
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"ANGELA_TELEGRAM_MIND_USER_ID":"42"}):
            asyncio.run(scenario(Path(temp)))
