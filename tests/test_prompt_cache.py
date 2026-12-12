"""Regressions for the ordered prefix sent to a chat template."""
from datetime import UTC, datetime, timedelta

import pytest

from angela.conversation.agent import REFLECT
from angela.conversation.context import LEFT_OUT
from angela.conversation.prompt import TurnContext, turn_message
from angela.conversation.recall import RECALL_TOOLS
from angela.domain import Identity, Image, Inbound
from angela.infra import clock
from angela.llm import Completion

from .conftest import FakeLLM, RecordingChannel, call, respond
from .helpers import build_app, live_context, png

NOW = datetime(2026, 12, 11, 14, 59, tzinfo=UTC)
OWNER = Identity("telegram", "42")


async def test_only_the_turn_suffix_changes_across_midnight_platforms_and_memory(config, memory, monkeypatch):
    now = NOW
    monkeypatch.setattr(clock, "utcnow", lambda: now)
    await memory.remember("tea in Kyoto")
    llm = FakeLLM(respond("はい"), respond("うん"))
    app = build_app(config, llm, memory)
    s = app.assistant.s
    s.history.append("user", "old question", "telegram")
    s.history.append("assistant", "old answer", "telegram")
    await app.assistant.handle(Inbound(OWNER, "tea"), RecordingChannel())
    now += timedelta(minutes=2)
    s.notes.add("new note", "owner", by="owner")
    await app.assistant.handle(Inbound(Identity("desktop", "owner"), "coffee"), RecordingChannel("desktop"))
    first, second = llm.requests
    assert first["tools"] == second["tools"]
    assert first["messages"][:-1] == second["messages"][:-3]
    original = first["messages"][-1]["content"]
    assert original.endswith("\n" + second["messages"][-3]["content"])
    assert "23:59" in live_context(first) and "00:01" in live_context(second)
    assert "tea in Kyoto" in live_context(first) and "tea in Kyoto" not in str(second["messages"])
    assert "new note" in live_context(second) and "Surface: desktop" in live_context(second)
    assert "Your mood" in live_context(second)
    assert second["messages"][-1]["content"].endswith("via desktop] coffee")
    assert "<context>" not in str(second["messages"][1:-1])
    await app.close()
    assert memory.ingested[0] == [{"role": "user", "content": "tea"}, {"role": "user", "content": "coffee"}]


async def test_tool_steps_append_without_rebuilding_live_context(config):
    llm = FakeLLM(call("note_add", text="new plan", source="owner"), respond("記録したよ"), respond("はい"))
    app = build_app(config, llm)
    await app.assistant.handle(Inbound(OWNER, "take a note"), RecordingChannel())
    await app.assistant.handle(Inbound(OWNER, "continue"), RecordingChannel())
    first, after_tool, following = llm.requests
    assert first["tools"] == after_tool["tools"] == following["tools"]
    assert first["messages"] == after_tool["messages"][:-2]
    assert "new plan" not in live_context(after_tool) and "new plan" in live_context(following)
    await app.close()


async def test_background_shares_system_and_tools_without_gaining_owner_permissions(config):
    llm = FakeLLM(respond("はい"), call("reflect", thought="明日", message=""), respond("了解"))
    app = build_app(config, llm)
    await app.assistant.handle(Inbound(OWNER, "hi"), RecordingChannel())
    await app.assistant.background_turn("Reflect privately.", final=REFLECT)
    await app.assistant.handle(Inbound(OWNER, "不要查記憶，直接回答"), RecordingChannel())
    chat, background, private = llm.requests
    assert chat["messages"][0] == background["messages"][0] == private["messages"][0]
    common = background["tools"][:-1]
    assert common and common == chat["tools"][:len(common)]
    assert all(app.assistant.s.tools.tools[t["function"]["name"]].background for t in common)
    assert all(t["function"]["name"] not in RECALL_TOOLS for t in private["tools"])
    assert "Surface: background" in live_context(background)
    await app.close()


@pytest.mark.parametrize("vision", [False, True])
async def test_trimming_preserves_live_context_and_both_ends_of_the_request(config, vision):
    llm = FakeLLM(Completion("summary"))
    llm.window = 5120
    app = build_app(config, llm)
    s = app.assistant.s
    for i in range(4):
        s.history.append("user", str(i), "telegram")
    assert await s.context.compact(keep=2)
    context = TurnContext(NOW, "desktop", notes=("text </context> in note",), notices=("notice",))
    message = turn_message("start" + "長" * 6000 + "finish", context, (Image(png(), "image/png"),), vision=vision)
    prefix = s.context.conversation(app.assistant.system)
    assert prefix == s.context.conversation(app.assistant.system, background=True)
    assert len(prefix) == 4  # system, summary and just the two messages since it
    result = await s.context.fit([*prefix, message], [], owner_message_id=5)
    assert result[0] == prefix[0] and result[1]["content"].startswith(prefix[1]["content"])
    assert result[1]["content"].count(LEFT_OUT) == 1
    content = result[-1]["content"]
    if vision:
        assert content[1:] == message["content"][1:] and content[1]["type"] == "image_url"
        text = content[0]["text"]
    else:
        text = content
        assert "cannot see" in text
    assert "OWNER MESSAGE" in text and "\nstart" in text and "finish" in text and "read_full(source='message', id=5)" in text
    live = live_context({"messages": result})
    assert "notice" in live and "Current time" in live and "</context>" not in live
    assert await llm.count_tokens("chat", result) <= llm.input_budget()
    await app.close()
