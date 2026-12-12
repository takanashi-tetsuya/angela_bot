"""Token-based context, compaction, tool traces, working notes, recall planning and the memory queue."""
import asyncio

import httpx
import pytest

from angela.config import ModelsConfig
from angela.conversation import commands
from angela.domain import Identity, Inbound
from angela.infra import clock
from angela.infra.slot import InferenceSlot
from angela.llm import LLM, Completion

from .conftest import FakeLLM, RecordingChannel, call, make_config, respond
from .helpers import build_app, live_context

OWNER = Identity("telegram", "42")


async def say(app, text):
    channel = RecordingChannel()
    await app.assistant.handle(Inbound(OWNER, text), channel)
    return channel


# ---- context window ------------------------------------------------------------
async def test_long_conversation_is_compacted_into_a_stored_summary(tmp_path, memory):
    config = make_config(tmp_path, conversation={"keep_recent_messages": 4})
    llm = FakeLLM(Completion("- Owner talked about Kyoto."), Completion("- Owner is planning a trip to Kyoto in May."),
                  respond("いいね"))
    llm.window = 8192
    app = build_app(config, llm, memory)
    history = app.assistant.s.history
    for index in range(30):
        history.append("user", f"京都旅行の相談 その{index} " + "話" * 80, "telegram")
        history.append("assistant", f"返事 {index} " + "うん" * 40, "telegram")
    await say(app, "それで、宿はどうしよう？")
    # The fold is too big for one summary request, so it is summarized in two parts, the second building on the first.
    first, second, chat = llm.requests
    assert first["task"] == second["task"] == "fast"
    assert "京都旅行の相談 その0" in first["messages"][1]["content"]
    assert "EARLIER SUMMARY:\n- Owner talked about Kyoto." in second["messages"][1]["content"]
    messages = chat["messages"]
    assert "Owner is planning a trip to Kyoto in May." in messages[1]["content"]
    assert "その0 " not in "".join(str(m["content"]) for m in messages)  # folded away
    assert len(messages) == 2 + 4 + 1  # system, summary, kept messages, current request
    assert await llm.count_tokens("chat", messages) <= 8192 * 0.7
    # The raw messages are still there for search_history.
    result = await app.assistant.s.tools.call("search_history", {"terms": ["その0 "]}, _ctx())
    assert "京都旅行の相談 その0" in result.content


async def test_summary_failure_still_frees_room(tmp_path, memory):
    from angela.llm import LLMError

    config = make_config(tmp_path, conversation={"keep_recent_messages": 2})
    llm = FakeLLM(LLMError("down"), respond("うん"))
    llm.window = 8192
    app = build_app(config, llm, memory)
    for index in range(30):
        app.assistant.s.history.append("user", f"msg {index} " + "x" * 400, "telegram")
    await say(app, "hi")
    summary = llm.requests[-1]["messages"][1]["content"]
    assert "search_history" in summary and "were left out" in summary
    assert len(llm.requests[-1]["messages"]) == 2 + 2 + 1


async def test_recent_tool_work_is_shown_in_the_next_turns(config, memory):
    llm = FakeLLM(call("note_add", text="Owner's sister is Mio", source="owner"), respond("覚えたよ"),
                  respond("ミオさんだね"))
    app = build_app(config, llm, memory)
    await say(app, "妹はミオっていうの")
    await say(app, "妹の名前は？")
    messages = llm.requests[-1]["messages"]
    calls = [m for m in messages if m.get("tool_calls")]
    assert calls and calls[0]["tool_calls"][0]["function"]["name"] == "note_add"
    assert all(c["function"]["name"] != "respond" for m in calls for c in m["tool_calls"])
    assert {"role": "tool", "tool_call_id": "call_note_add", "content": "added note #1"} in messages


async def test_fit_shortens_old_tool_results_inside_a_turn(tmp_path, memory):
    llm = FakeLLM()
    llm.window = 4096
    app = build_app(make_config(tmp_path), llm, memory)
    asked = {"role": "assistant", "content": "", "tool_calls": [{"id": "1", "type": "function",
             "function": {"name": "read_web_page", "arguments": "{}"}}]}
    again = {"role": "assistant", "content": "", "tool_calls": [{"id": "2", "type": "function",
             "function": {"name": "read_web_page", "arguments": "{}"}}]}
    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "q"},
                asked, {"role": "tool", "tool_call_id": "1", "content": "data " * 3000},
                again, {"role": "tool", "tool_call_id": "2", "content": "more"}]
    fitted = await app.assistant.s.context.fit(messages, [])
    assert len(fitted[3]["content"]) < 2000 and "cut to fit" in fitted[3]["content"]
    assert fitted[4:] == messages[4:]
    assert await llm.count_tokens("chat", fitted) <= llm.input_budget()


# ---- token counting ------------------------------------------------------------
def models(**route):
    return ModelsConfig(routes={"a": {"base_url": "http://a.invalid/v1", "model": "m", **route}}, tasks={"chat": ["a"]})


async def test_tokens_come_from_the_server_tokenizer_when_configured():
    def handler(request):
        assert request.url.path == "/tokenize"
        return httpx.Response(200, json={"tokens": list(range(100))})

    llm = LLM(models(tokenize_url="http://a.invalid/tokenize", context_window=131072),
              httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    assert llm.context_window() == 131072
    assert await llm.count_tokens("chat", [{"role": "user", "content": "hello"}]) == 108


async def test_estimate_calibrates_from_full_usage_including_cache(caplog):
    caplog.set_level("DEBUG", logger="angela.llm.client")

    def handler(request):
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}],
                                         "usage": {"prompt_tokens": 2000, "prompt_tokens_details": {"cached_tokens": 1750}}})

    llm = LLM(models(), httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    messages = [{"role": "user", "content": "word " * 1000}]
    before = await llm.count_tokens("chat", messages)
    completion = await llm.complete("chat", messages)
    assert completion.prompt_tokens == 2000 and completion.cached_tokens == 1750
    assert "cached 1750/2000 prompt tokens" in caplog.text and "word word" not in caplog.text
    after = await llm.count_tokens("chat", messages)
    assert before < 2000 <= after <= 2000 * 1.1


# ---- working notes ------------------------------------------------------------
async def test_notes_are_in_every_prompt_within_budget_and_keep_versions(tmp_path, memory):
    config = make_config(tmp_path, conversation={"notes_tokens": 22})
    llm = FakeLLM(respond("うん"))
    app = build_app(config, llm, memory)
    notes = app.assistant.s.notes
    notes.add("Owner seems stressed about the exam and the move", "inferred", by="angela")
    old = notes.add("Owner's exam is on 12-20", "owner", by="angela")
    notes.revise(old.id, "Owner's exam moved to 12-22", by="angela")
    await say(app, "おはよう")
    live = live_context(llm.requests[0])
    assert "[owner said] Owner's exam moved to 12-22" in live
    assert "older note(s) not shown" in live
    assert [v[0] for v in notes.versions(old.id)] == ["added", "revised"]
    listing = await commands.run(app.assistant, "/notes", "telegram")
    assert "あなたが言ったこと" in listing and "わたしの推測" in listing
    assert await commands.run(app.assistant, f"/notes delete {old.id}", "telegram") == "消したよ。"
    assert [v[0] for v in notes.versions(old.id)] == ["added", "revised", "deleted"]


async def test_angela_cannot_delete_notes_in_background(config, memory):
    app = build_app(config, FakeLLM(), memory)
    names = [t["function"]["name"] for t in app.assistant.s.tools.schemas(background=True)]
    assert "note_add" in names and "note_update" in names and "note_delete" not in names
    assert "remember" not in names  # background work never writes owner facts


# ---- recall planning ------------------------------------------------------------
async def test_recall_is_planned_from_the_recent_conversation(tmp_path, memory):
    config = make_config(tmp_path)
    config = config.model_copy(update={"memory": config.memory.model_copy(update={"plan_recall": True})})
    await memory.remember("Owner's sister Mio lives in Osaka")
    await memory.remember("Owner likes tea")
    llm = FakeLLM({"queries": ["Mio Osaka"]}, respond("大阪だよね"))
    app = build_app(config, llm, memory)
    app.assistant.s.history.append("user", "妹のミオが遊びに来るんだ", "telegram")
    await say(app, "彼女どこに住んでたっけ？")
    plan, chat = llm.requests
    assert plan["task"] == "fast" and "妹のミオが遊びに来る" in plan["messages"][1]["content"]
    live = live_context(chat)
    assert "Mio lives in Osaka" in live and "likes tea" not in live


async def test_recall_falls_back_to_the_message_when_planning_fails(tmp_path, memory):
    config = make_config(tmp_path)
    config = config.model_copy(update={"memory": config.memory.model_copy(update={"plan_recall": True})})
    await memory.remember("Owner likes tea")
    llm = FakeLLM(Completion("not json"), respond("紅茶ね"))
    app = build_app(config, llm, memory)
    await say(app, "tea")
    assert "Owner likes tea" in live_context(llm.requests[-1])


# ---- memory writes ------------------------------------------------------------
class FlakyMemory:
    def __init__(self):
        self.fail = True
        self.batches = []

    async def ingest(self, messages, metadata=None):
        if self.fail:
            raise RuntimeError("qdrant locked")
        self.batches.append((messages, metadata))

    async def search(self, query, limit):
        return []

    async def remember(self, fact, metadata=None):
        await self.ingest([{"role": "user", "content": fact}], metadata)


async def test_memory_queue_batches_owner_words_and_survives_failures(tmp_path):
    from angela.infra.db import Database
    from angela.memory.writer import MemoryWriter

    config = make_config(tmp_path, memory={"batch_size": 3})
    db = Database(tmp_path / "q.sqlite")
    flaky = FlakyMemory()
    writer = MemoryWriter(db, flaky, InferenceSlot(), config.memory)
    for text in ("妹はミオ", "来週京都に行く", "紅茶が好き", "猫を飼ってる"):
        writer.owner_said(text, "telegram")
    assert await writer.write_due() == 0  # Mem0 failed: all kept, retried later
    assert writer.pending_count() == 4
    retry_at = db.one("SELECT next_try_at FROM memory_queue LIMIT 1")["next_try_at"]
    assert clock.parse(retry_at) > clock.utcnow()
    # A restart: a new writer on the same database still has them.
    flaky.fail = False
    writer = MemoryWriter(db, flaky, InferenceSlot(), config.memory)
    await writer.flush()
    assert writer.pending_count() == 0
    assert [len(messages) for messages, _ in flaky.batches] == [3, 1]
    assert all(m["role"] == "user" for messages, _ in flaky.batches for m in messages)
    assert flaky.batches[0][1]["source"] == "owner_words" and flaky.batches[0][1]["said_from"]


async def test_background_memory_writes_wait_for_the_owner(tmp_path):
    slot = InferenceSlot()
    order = []

    async def owner():
        async with slot.owner_turn():
            order.append("owner start")
            await asyncio.sleep(0.05)
            order.append("owner end")

    async def background():
        await asyncio.sleep(0.01)
        async with slot.background(), slot.request():
            order.append("memory write")

    await asyncio.gather(owner(), background())
    assert order == ["owner start", "owner end", "memory write"]


def _ctx():
    from angela.tools import ToolContext

    return ToolContext("telegram", "")



async def test_shutdown_releases_local_qdrant_even_if_flush_fails(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from angela.app import build

    config = make_config(tmp_path, logging={"api_requests": True})
    app = build(config)
    monkeypatch.setattr(app.assistant.s.writer, "flush", AsyncMock(side_effect=RuntimeError("test failure")))
    with pytest.raises(RuntimeError, match="test failure"):
        await app.close()
    # Keep the previous app referenced so __del__ cannot release the lock for us.
    second = build(config)
    await second.close()


async def test_shutdown_does_not_submit_an_inflight_memory_batch_twice(tmp_path, monkeypatch, memory):
    app = build_app(make_config(tmp_path, memory={"batch_size": 1}), FakeLLM(), memory)
    started, finish = asyncio.Event(), asyncio.Event()
    calls = []

    async def ingest(messages, metadata):
        calls.append(messages)
        started.set()
        await finish.wait()

    monkeypatch.setattr(memory, "ingest", ingest)
    writer = app.assistant.s.writer
    writer.owner_said("once", "telegram")
    task = asyncio.create_task(writer.run())
    await asyncio.wait_for(started.wait(), 3)
    task.cancel()
    await asyncio.sleep(0)
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await app.close()
    assert len(calls) == 1
