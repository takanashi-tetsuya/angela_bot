"""Ordinary desktop chat reopens its own delivered personal evidence after a restart."""
import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import numpy as np
import pytest

from packages.plugins.memory.src.sennmem import pq16
from packages.protocol.contracts.identity import PlatformIdentity
from services.core.adapters.desktop import DesktopChat
from services.core.agent import DesktopSession
from services.core.chatbot import settings, startup
from services.core.chatbot.llm.engine import GenerationText
from services.core.chatbot.web_terms import classify_chat_turn
from services.core.event_bus import EventBus


@pytest.mark.parametrize(("statement", "question"), [
    ("我今天看了魔法使いの夜這個電影。", "今日私が観た映画のタイトルは何だっけ？"),
    ("今日は『魔法使いの夜』という映画を観たよ。", "你還記得我今天看了什麼電影嗎？"),
])
def test_delivered_chat_is_recalled_after_a_desktop_restart(tmp_path, monkeypatch, statement, question):
    title = "魔法使いの夜"
    answer = f"今日は『{title}』を観たって言っていたわ。"
    classifications = []
    writer_prompts = []

    async def generate(**kwargs):
        if kwargs.get("task_context") == "chat:route":
            classifications.append(json.loads(kwargs["messages"][0].content)["message"])
            # A general classifier can miss a question about personal experience.
            return GenerationText('{"terms":[],"memory_scope":"none","social_plan":false}', finish_reason="stop")
        current = kwargs["messages"][-1].content
        if current == statement:
            return GenerationText("そうなのね。どの場面が印象に残った？", finish_reason="stop")
        assert current == question
        # The current Core restores the delivered working context as well as
        # recalling the long-term source; both must contain the actual statement.
        assert any(statement == row.content for row in kwargs["messages"][:-1])
        writer_prompts.append(kwargs["system_prompt"])
        reply = answer if statement in kwargs["system_prompt"] else "どの映画だったか、覚えていないわ。"
        return GenerationText(reply, finish_reason="stop")

    model = SimpleNamespace(generate_response=generate)
    monkeypatch.setattr(startup.EngineFactory, "create", lambda *_: model)
    # Keep the production PQ16 selection, L1 traversal and episode lookup. The
    # isolated single-source fixture needs neither the desktop weights nor an API.
    encoder = SimpleNamespace(encode=lambda texts: np.ones((len(texts), 16), dtype=np.float32))
    monkeypatch.setattr(pq16, "encoder", lambda: (encoder, "integration-test"))
    monkeypatch.setattr(settings, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(startup, "PROJECT_ROOT", tmp_path)
    outbound = AsyncMock(side_effect=AssertionError("private recall reached web search"))
    monkeypatch.setattr("services.core.chatbot.runtime.AdapterRuntime._look_up_mentions", outbound)

    async def turn(text):
        desktop = DesktopChat()
        bus = EventBus()
        session = DesktopSession(desktop, Mock(), bus)
        session.tasks.call = AsyncMock()
        replies = []
        async def receive(event):
            if event["type"] == "chat.reply":
                replies.append(event["payload"]["text"])
        bus.subscribe(receive)
        try:
            await session.handle({"type":"chat.send", "payload":{"text":text}})
            await session.turn
            if text == statement:
                identity = PlatformIdentity("desktop", "local")
                sources = desktop._runtime.memory.recent_sources(identity, identity.key + ":session:default")
                assert [content for _, content in sources] == [statement]
        finally:
            await session.close()
            await desktop.close()
        return "".join(replies)

    with patch.dict(os.environ, {"ANGELA_HOME": str(tmp_path), "SENNMEM_MEMORY_MODE": "baseline",
                                 "AEVNEMA_DIALOG_DIR": str(tmp_path / "dialog"),
                                 "AEVNEMA_SOCIAL_REASONING":"false"}):
        assert asyncio.run(turn(statement)) == "そうなのね。どの場面が印象に残った？"
        assert asyncio.run(turn(question)) == answer
    assert classifications == [statement]
    assert statement in writer_prompts[0]
    outbound.assert_not_awaited()


@pytest.mark.parametrize("question", ["今天有什麼電影上映？", "今日観る映画を選ぶなら、何がおすすめ？",
                                      "『魔法使いの夜』の監督は誰？", "我想看一部電影，有什麼推薦？"])
def test_public_film_questions_keep_the_ordinary_router(question):
    model = SimpleNamespace(generate_response=AsyncMock(return_value=GenerationText(
        '{"terms":[],"memory_scope":"knowledge","social_plan":false}', finish_reason="stop")))
    route = asyncio.run(classify_chat_turn(question, model))
    contexts = [call.kwargs["task_context"] for call in model.generate_response.await_args_list]
    assert contexts in (["chat:route"], ["chat:route", "web:public-mentions"])
    assert route.memory_scope == "knowledge"
