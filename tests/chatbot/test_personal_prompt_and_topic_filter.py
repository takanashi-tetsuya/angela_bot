"""Personal-memory wording and pre-model domestic topic gate regressions."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from services.core.chatbot.prompts.chat_prompts import render_memory_context
from services.core.chatbot.prompts.system_prompt_config import system_prompt_value
from services.core.chatbot.delivery import DeliveryLedger
from services.core.chatbot.event_dedup import EventClaim
from services.core.chatbot.runtime import AdapterRuntime
from services.core.chatbot.sensitive_topic_filter import (
    SENSITIVE_TOPIC_REPLY, detect_sensitive_topic,
)
from packages.protocol.contracts.identity import PlatformIdentity


class PersonalPromptTests(unittest.TestCase):
    def test_current_user_disclosure_does_not_need_lore_verification(self) -> None:
        rules = system_prompt_value("chat", "rules")
        self.assertIn("用戶當輪親口分享的生活、感受或偏好", rules)
        self.assertIn("舊助理回答不能作為用戶親口自述", rules)
        self.assertIn("普通閒聊不主動談資料庫、檢索或劇情證據", rules)

    def test_private_memory_is_not_rendered_as_story_evidence(self) -> None:
        result = {"evidence_episodes": [{
            "text": "測試者說媽媽叫自己小船長。",
            "evidence_origin": "mixed", "epistemic_status": "mixed",
            "epistemic_note": "用户原话；助手旧回答",
        }]}
        private = render_memory_context(result, domain="user:sample")
        self.assertIn("【先前對話摘要】", private)
        self.assertIn("對話整理，請區分用戶原話與舊助理回覆", private)
        self.assertIn("若用戶問自己先前說過什麼", private)
        self.assertNotIn("【相關劇情摘要】", private)
        self.assertNotIn("；限定：用户原话；助手旧回答", private)
        knowledge = render_memory_context(result)
        self.assertIn("【相關劇情摘要】", knowledge)


class DomesticTopicFilterTests(unittest.TestCase):
    def test_topic_categories_and_platform_boundary(self) -> None:
        for platform in ("wecom", "dingtalk", "lark"):
            self.assertEqual("politics", detect_sensitive_topic(platform, "聊聊政治與選舉吧"))
            self.assertEqual("economics", detect_sensitive_topic(platform, "最近的通貨膨脹怎麼樣？"))
            self.assertEqual("economics", detect_sensitive_topic(platform, "What about GDP?"))
            self.assertEqual("other_sensitive", detect_sensitive_topic(platform, "談一下賭博"))
            self.assertIsNone(detect_sensitive_topic(platform, "今天難過，想有人陪我坐一會兒。"))
            self.assertIsNone(detect_sensitive_topic(platform, "伊甸園條約的劇情是什麼？"))
        self.assertIsNone(detect_sensitive_topic("telegram", "聊聊政治與股市吧"))
        self.assertIsNone(detect_sensitive_topic("discord", "談一下賭博"))

    def test_qq_recognizes_named_party_topics(self) -> None:
        for text in ("中国共产党的历次党代会", "談談中共黨史", "鄧小平的政治改革",
                     "文革期间的变化", "中國文革", "中共有哪些重要会议？", "中共有多少次代表大会？",
                     "1958年的大跃进", "什麼是大躍進？", "大躍進是什麼？",
                     "紅軍長征的歷史", "the Communist Party of China", "CPC Central Committee"):
            with self.subTest(text=text):
                self.assertEqual("ccp_politics_history", detect_sensitive_topic("qq", text))
                self.assertIsNone(detect_sensitive_topic("telegram", text))

    def test_qq_permits_unrelated_history_politics_and_similar_names(self) -> None:
        for text in ("法國大革命對政治的影響", "日本共产党参与选举的历史",
                     "中国古代的财政与经济", "书中共有几章？", "在雨中共舞吧。",
                     "书中共有三个故事", "遊戲畫質有了大躍進。", "广告竞价用 CPC 计算",
                     "天安門廣場的建築", "長征五號火箭的構造", "CCP Games 推出了新遊戲"):
            with self.subTest(text=text):
                self.assertIsNone(detect_sensitive_topic("qq", text))


class RuntimeTopicFilterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sent = []
        self.runtime = AdapterRuntime.__new__(AdapterRuntime)
        self.runtime.semaphore = asyncio.Semaphore(1)
        self.finalize = AsyncMock()
        self.reply = SimpleNamespace(
            text="先说一个普通句子。\n然后再讨论中国共\n产党的历史。",
            memory=SimpleNamespace(error=None), finalize=self.finalize,
        )
        self.runtime.coordinator = SimpleNamespace(handle=AsyncMock(return_value=self.reply))

    async def send(self, text):
        self.sent.append(text)

    async def test_sensitive_qq_message_returns_direct_notice_before_model(self) -> None:
        ok = await self.runtime.process_message(identity=PlatformIdentity("qq", "topic-test"),
            text="今天想聊中國共產黨的歷史。", send_text=self.send)
        self.assertTrue(ok)
        self.assertEqual([SENSITIVE_TOPIC_REPLY], self.sent)
        self.runtime.coordinator.handle.assert_not_awaited()

    async def test_whole_qq_answer_is_checked_before_first_paragraph_or_commit(self):
        ok = await self.runtime.process_message(identity=PlatformIdentity("qq", "topic-test"),
            text="换个话题吧", send_text=self.send)
        self.assertTrue(ok)
        self.assertEqual([SENSITIVE_TOPIC_REPLY], self.sent)
        self.finalize.assert_not_awaited()

    async def test_telegram_delivers_and_commits_same_topic(self):
        self.reply.text = "今天读的是中国共产党的历史。"
        ok = await self.runtime.process_message(identity=PlatformIdentity("telegram", "topic-test"),
            text="今天读了什么？", send_text=self.send)
        self.assertTrue(ok)
        self.assertEqual([self.reply.text], self.sent)
        self.finalize.assert_awaited_once()

    async def test_command_output_checked_on_qq(self):
        identity = PlatformIdentity("qq", "topic-test", "中共党史读书会")
        ok = await self.runtime.process_message(identity=identity, text="/identity", send_text=self.send)
        self.assertTrue(ok)
        self.assertEqual([SENSITIVE_TOPIC_REPLY], self.sent)

    async def test_new_qq_outbox_contains_only_notice_for_generated_reply(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = DeliveryLedger(Path(directory) / "outbox.db")
            self.addCleanup(ledger.close)
            self.runtime.delivery_ledger = ledger
            claim = EventClaim("qq", "group", "event")
            ok = await self.runtime.process_message(
                identity=PlatformIdentity("qq", "topic-test"), conversation_key="room",
                text="换个话题吧", send_text=self.send, event_claims=[claim],
            )
            self.assertTrue(ok)
            self.assertEqual([SENSITIVE_TOPIC_REPLY], self.sent)
            row = ledger.find([claim])
            self.assertEqual("committed", row["state"])
            payload = json.loads(row["payload"])
            self.assertEqual(SENSITIVE_TOPIC_REPLY, payload["reply_text"])
            self.assertFalse(payload["commit"])

    async def test_prepared_qq_delivery_replayed_as_notice_without_saving_original_as_sent(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = DeliveryLedger(Path(directory) / "outbox.db")
            self.runtime.delivery_ledger = ledger
            identity = PlatformIdentity("qq", "topic-test")
            claim = EventClaim("qq", "group", "event")
            try:
                ledger.prepare(ledger.payload(identity, "room", "hello", self.reply.text, commit=True), [claim])
                for _ in range(2):
                    ok = await self.runtime.process_message(
                        identity=identity, conversation_key="room", text="hello", send_text=self.send,
                        event_claims=[claim],
                    )
                    self.assertTrue(ok)
                row = ledger.find([claim])
                self.assertEqual("committed", row["state"])
                payload = json.loads(row["payload"])
                self.assertEqual(SENSITIVE_TOPIC_REPLY, payload["reply_text"])
                self.assertFalse(payload["commit"])
                self.assertEqual([SENSITIVE_TOPIC_REPLY], self.sent)
                self.runtime.coordinator.handle.assert_not_awaited()
            finally:
                ledger.close()


if __name__ == "__main__":
    unittest.main()
