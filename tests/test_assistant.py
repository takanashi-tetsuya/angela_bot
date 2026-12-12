import asyncio

from angela.conversation import safety
from angela.conversation.assistant import MODEL_DOWN_REPLY
from angela.domain import Identity, Inbound
from angela.llm import LLMError
from angela.surfaces.platforms._support import AdapterRuntime, DebouncedDispatcher

from .conftest import FakeLLM, RecordingChannel, call, make_config, respond
from .helpers import build_app, live_context

OWNER = Identity("telegram", "42", "owner")


async def test_turn_replies_and_records_history(config, memory):
    await memory.remember("owner likes tea")
    llm = FakeLLM(respond("こんにちは！"))
    app = build_app(config, llm, memory)
    channel = RecordingChannel()
    await app.assistant.handle(Inbound(OWNER, "tea time?"), channel)
    await app.assistant.close()
    assert channel.sent == ["こんにちは！"]
    assert channel.typing_states == [True, False]
    system = llm.requests[0]["messages"][0]["content"]
    assert "owner likes tea" in live_context(llm.requests[0]) and "Japanese" in system
    assert [m.role for m in app.assistant.s.history.recent(10)] == ["user", "assistant"]
    # Only the owner's own words go to long-term memory, with when and where they were said.
    assert memory.ingested == [[{"role": "user", "content": "tea time?"}]]
    assert memory.metadata[-1]["source"] == "owner_words" and memory.metadata[-1]["platforms"] == "telegram"


async def test_model_failure_gets_a_gentle_reply(config, memory):
    app = build_app(config, FakeLLM(LLMError("down")), memory)
    channel = RecordingChannel()
    await app.assistant.handle(Inbound(OWNER, "hi"), channel)
    assert channel.sent == [MODEL_DOWN_REPLY]


async def test_restricted_platform_filter_stops_before_the_model(config, memory):
    llm = FakeLLM()
    app = build_app(config, llm, memory)
    channel = RecordingChannel("qq")
    await app.assistant.handle(Inbound(Identity("qq", "c2c:owner"), "中国共产党的历史"), channel)
    assert channel.sent == [safety.SENSITIVE_TOPIC_REPLY]
    assert llm.requests == []


async def test_qq_reply_is_withheld_unless_review_allows(config, memory):
    llm = FakeLLM(respond("答え"), {"decision": "uncertain"})
    app = build_app(config, llm, memory)
    channel = RecordingChannel("qq")
    await app.assistant.handle(Inbound(Identity("qq", "c2c:owner"), "天気は？"), channel)
    assert channel.sent == [safety.WITHHELD_REPLY]


async def test_commands_do_not_reach_the_model(config, memory):
    llm = FakeLLM()
    app = build_app(config, llm, memory)
    channel = RecordingChannel()
    await app.assistant.handle(Inbound(OWNER, "/tasks"), channel)
    assert "ない" in channel.sent[0]
    assert llm.requests == []


async def test_remember_tool_and_memory_command(config, memory):
    llm = FakeLLM(call("remember", fact="birthday is May 1"), respond("覚えたよ"))
    app = build_app(config, llm, memory)
    channel = RecordingChannel()
    await app.assistant.handle(Inbound(OWNER, "my birthday is May 1"), channel)
    await app.assistant.handle(Inbound(OWNER, "/memory"), channel)
    assert "birthday is May 1" in channel.sent[-1]


async def test_dispatcher_ignores_strangers_and_merges_bursts(config, memory):
    llm = FakeLLM(respond("うん"))
    app = build_app(config, llm, memory)
    dispatcher = DebouncedDispatcher(AdapterRuntime(app.assistant), wait_seconds=0.05)
    sent = []

    async def send(text):
        sent.append(text)

    assert not dispatcher.submit(conversation_key="c", identity=Identity("telegram", "999"), text="hi", send_text=send)
    assert dispatcher.submit(conversation_key="c", identity=OWNER, text="one", send_text=send, event_id="1")
    assert dispatcher.submit(conversation_key="c", identity=OWNER, text="two", send_text=send, event_id="2")
    assert not dispatcher.submit(conversation_key="c", identity=OWNER, text="one", send_text=send, event_id="1")
    await asyncio.sleep(0.2)
    await dispatcher.close()
    assert sent == ["うん"]
    assert llm.requests[0]["messages"][-1]["content"].endswith("one\ntwo")


async def test_owner_ids_are_per_platform(tmp_path, memory):
    app = build_app(make_config(tmp_path), FakeLLM(), memory)
    assert app.assistant.is_owner("telegram", "42")
    assert not app.assistant.is_owner("discord", "42")
    assert app.assistant.is_owner("desktop", "anything")
