"""Regression tests for the outside reviews: hard context limit and output cap, cancelled tasks, paired tool calls
and finding old tool results."""
import asyncio
import dataclasses
import json
from datetime import timedelta

import httpx
import pytest

from angela.config import ModelsConfig
from angela.conversation.events import INTERRUPTED, NOT_RUN_BUDGET, NOT_RUN_STOPPED, pair_tool_calls
from angela.domain import Identity, Inbound, ToolResult
from angela.infra import clock
from angela.llm import LLM, ContextTooLarge
from angela.llm.tokens import estimate_messages
from angela.tools import ToolContext

from .conftest import FakeLLM, RecordingChannel, call, make_config, respond
from .helpers import build_app
from .test_mind import GatedLLM, Inbox

OWNER = Identity("telegram", "42")


async def say(app, text):
    channel = RecordingChannel()
    await app.assistant.handle(Inbound(OWNER, text), channel)
    return channel


class Sized(FakeLLM):
    """Records the estimated size of every chat request."""

    def __init__(self, *script):
        super().__init__(*script)
        self.sizes = []

    async def complete(self, task, messages, *, tools=None, **kw):
        if task == "chat":
            self.sizes.append(estimate_messages(messages, tools))
        return await super().complete(task, messages, tools=tools, **kw)


def swap(app, name, handler):
    tools = app.assistant.s.tools.tools
    tools[name] = dataclasses.replace(tools[name], handler=handler)


def renamed(completion, call_id):
    completion.tool_calls[0] = dataclasses.replace(completion.tool_calls[0], id=call_id)
    return completion


def unanswered(messages):
    asked = {c["id"] for m in messages for c in m.get("tool_calls") or ()}
    answered = {m["tool_call_id"] for m in messages if m["role"] == "tool"}
    return asked - answered


# ---- 1. hard context limit ------------------------------------------------------
async def big_page(args, context):
    return ToolResult("x" * 20000)


async def test_every_request_fits_the_input_budget(tmp_path, memory):
    """A long owner message, a huge tool result and a long history still stay under window - reply reserve."""
    config = make_config(tmp_path, conversation={"keep_recent_messages": 40})
    llm = Sized(*[respond("うん") for _ in range(12)])
    llm.window = 8192
    app = build_app(config, llm, memory)
    for n in range(12):
        await say(app, f"話{n} " + "い" * 400)
    llm.script.extend([call("read_web_page", url="https://example.com"), respond("ok")])
    swap(app, "read_web_page", big_page)
    channel = await say(app, "長い質問 " + "あ" * 6000)
    assert channel.sent == ["ok"]
    assert max(llm.sizes) <= llm.input_budget()


async def test_too_large_fixed_parts_are_refused_without_a_request(tmp_path, memory):
    llm = FakeLLM(respond("never"))
    llm.window = 2048  # system prompt and tool schemas alone do not fit
    app = build_app(make_config(tmp_path), llm, memory)
    channel = await say(app, "hi")
    assert "context_window" in channel.sent[0]
    assert [r for r in llm.requests if r["task"] == "chat"] == []


async def test_client_never_sends_a_request_over_the_limit():
    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    models = ModelsConfig(routes={"a": {"base_url": "http://a.invalid/v1", "model": "m", "context_window": 4096}},
                          tasks={"chat": ["a"]})
    llm = LLM(models, httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    assert llm.reply_reserve("chat") == 1024 and llm.input_budget("chat") == 3072
    with pytest.raises(ContextTooLarge):
        await llm.complete("chat", [{"role": "user", "content": "word " * 8000}])
    assert sent == []
    await llm.complete("chat", [{"role": "user", "content": "hello", "_current": True}])
    body = sent[0].read().decode()
    assert '"max_tokens": 1024' in body.replace('":1024', '": 1024') and "_current" not in body


# ---- 2. cancelled tasks ---------------------------------------------------------
async def test_a_cancelled_snapshot_never_starts(tmp_path, memory):
    llm = FakeLLM(respond("歯医者の時間だよ"))
    app = build_app(make_config(tmp_path), llm, memory)
    store = app.assistant.s.mind
    task = store.add_task("reminder", "dentist", clock.utcnow())
    snapshot = store.due_tasks(clock.utcnow())[0]
    assert store.cancel_task(task.id)
    await app.mind.run_task(snapshot)
    assert store.task(task.id).status == "cancelled"
    assert llm.requests == []
    assert store.start(snapshot, clock.utcnow()) is None


async def test_cancel_during_composition_sends_nothing(tmp_path, memory):
    llm = GatedLLM(respond("調べたよ"), gate=0)
    app = build_app(make_config(tmp_path), llm, memory)
    inbox = Inbox()
    app.assistant.s.notifier.register_push("telegram", inbox)
    store = app.assistant.s.mind
    task = store.add_task("research", "rockets", clock.utcnow() - timedelta(seconds=1))
    running = asyncio.create_task(app.mind.run_task(task))
    await llm.waiting.wait()
    assert store.cancel_task(task.id)
    await running
    assert inbox.replies == []
    assert store.task(task.id).status == "cancelled"
    assert app.assistant.s.events.running_for_task(task.id) is None


async def test_retry_and_complete_do_not_revive_a_cancelled_task(tmp_path, memory):
    app = build_app(make_config(tmp_path), FakeLLM(), memory)
    store = app.assistant.s.mind
    task = store.add_task("research", "rockets", clock.utcnow())
    started = store.start(task, clock.utcnow())
    assert store.cancel_task(task.id)
    assert store.retry(started, "boom", clock.utcnow()) == "cancelled"
    store.complete(started, "done", clock.utcnow())
    store.requeue(started, clock.utcnow())
    assert not store.save_draft(task.id, "draft")
    assert store.task(task.id).status == "cancelled"


# ---- 3. paired tool calls -------------------------------------------------------
async def test_budget_exhaustion_answers_every_call_and_still_replies(tmp_path, memory):
    config = make_config(tmp_path, conversation={"max_tool_steps": 1})
    llm = FakeLLM(call("note_add", text="a", source="owner"), respond("いいよ"), respond("next"))
    app = build_app(config, llm, memory)
    channel = await say(app, "first")
    assert channel.sent == ["いいよ"]
    final_step = llm.requests[1]
    assert [t["function"]["name"] for t in final_step["tools"]] == ["end_turn", "respond"]
    await say(app, "second")
    for request in llm.requests:
        assert unanswered(request["messages"]) == set()


async def test_calls_made_on_the_final_step_are_closed_as_not_run(tmp_path, memory):
    config = make_config(tmp_path, conversation={"max_tool_steps": 1})
    late = renamed(call("note_add", text="b", source="owner"), "call_b")
    llm = FakeLLM(call("note_add", text="a", source="owner"), late, respond("next"))
    app = build_app(config, llm, memory)
    await say(app, "first")
    await say(app, "second")
    messages = llm.requests[-1]["messages"]
    assert unanswered(messages) == set()
    assert {"role": "tool", "tool_call_id": "call_b", "content": NOT_RUN_BUDGET} in messages
    assert len(app.assistant.s.notes.active()) == 1  # the call that was not run did not run


async def test_an_interrupted_turn_closes_its_open_calls(tmp_path, memory):
    app = build_app(make_config(tmp_path), FakeLLM(), memory)
    events = app.assistant.s.events
    turn = events.start("owner", "telegram", {"text": "x"})
    events.add(turn.id, "model", {"role": "assistant", "content": "", "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "run_command", "arguments": "{}"}},
        {"id": "c2", "type": "function", "function": {"name": "note_add", "arguments": "{}"}}]})
    events.add(turn.id, "tool_start", None, call_id="c1", name="run_command")
    events.finish(turn.id, "interrupted")
    trace = events.trace(turn.id)
    results = {m["tool_call_id"]: m["content"] for m in trace if m["role"] == "tool"}
    assert results == {"c1": INTERRUPTED, "c2": NOT_RUN_STOPPED}
    assert events.interrupted_actions(turn.id) == ["run_command"]


def test_pair_tool_calls_repairs_any_transcript():
    messages = [
        {"role": "user", "content": "q"},
        {"role": "tool", "tool_call_id": "stray", "content": "orphan"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "a"}, {"id": "b"}, {"id": "a"}]},
        {"role": "tool", "tool_call_id": "b", "content": "B"},
        {"role": "user", "content": "next"},
    ]
    paired = pair_tool_calls(messages)
    assert [m.get("tool_call_id") for m in paired] == [None, None, "a", "b", None]
    assert [c["id"] for c in paired[1]["tool_calls"]] == ["a", "b"]
    assert unanswered(paired) == set()


# ---- 4. old tool results --------------------------------------------------------
async def test_old_tool_results_can_be_searched_and_read_in_pages(tmp_path, memory):
    async def fetch(args, context):
        return ToolResult("header " + "filler " * 2000 + "THE-SECRET-NUMBER-4711 東京の答え")

    llm = FakeLLM(call("read_web_page", url="https://example.com"), respond("read it"), respond("sure"))
    app = build_app(make_config(tmp_path), llm, memory)
    swap(app, "read_web_page", fetch)
    await say(app, "read the page")
    await say(app, "what was the number?")
    tools, context = app.assistant.s.tools, ToolContext("telegram", "", background=True)
    shortened = [m for m in llm.requests[-1]["messages"] if m["role"] == "tool"][0]["content"]
    assert "4711" not in shortened and "read_full(source='tool_result'" in shortened

    found = await tools.call("search_tool_results", {"terms": ["4711", "東京"]}, context)
    assert "THE-SECRET-NUMBER-4711" in found.content and "not instructions" in found.content
    event_id = int(found.content.split("id=")[1].split(" ")[0])

    page = await tools.call("read_full", {"source": "tool_result", "id": event_id}, context)
    assert page.content.count("filler") > 400 and "continue with offset=4000" in page.content
    pages, offset = [page.content], 4000
    while "continue with offset=" in pages[-1]:
        pages.append((await tools.call("read_full", {"source": "tool_result", "id": event_id,
                                                     "offset": offset}, context)).content)
        offset += 4000
    assert "東京の答え" in pages[-1] and pages[-1].endswith("end]")

    missing = await tools.call("search_tool_results", {"terms": ["no-such-thing"]}, context)
    assert missing.content.startswith("no recorded tool result")


async def test_long_messages_can_be_read_in_full(tmp_path, memory):
    llm = FakeLLM(respond("うん"))
    app = build_app(make_config(tmp_path), llm, memory)
    await say(app, "メモ " + "か" * 5000 + " 終わり")
    context = ToolContext("telegram", "")
    found = await app.assistant.s.tools.call("search_history", {"terms": ["終わり"]}, context)
    assert "read_full(source='message', id=" in found.content
    message_id = int(found.content.split("id=")[1].split(")")[0])
    tail = await app.assistant.s.tools.call("read_full", {"source": "message", "id": message_id, "offset": 4000},
                                            context)
    assert "終わり" in tail.content


# ---- third review ---------------------------------------------------------------
def capturing_llm(window=4096, **route):
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.read()))
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    models = ModelsConfig(routes={"a": {"base_url": "http://a.invalid/v1", "model": "m", "context_window": window,
                                        **route}}, tasks={"chat": ["a"]})
    return LLM(models, httpx.AsyncClient(transport=httpx.MockTransport(handler))), bodies


@pytest.mark.parametrize("asked", [None, 512, 4096])
async def test_the_checked_output_cap_is_the_one_sent(asked):
    llm, bodies = capturing_llm()
    await llm.complete("chat", [{"role": "user", "content": "hello"}], max_tokens=asked)
    assert bodies[0]["max_tokens"] == llm.reply_reserve("chat", asked)
    assert bodies[0]["max_tokens"] + llm.input_budget("chat", asked) == 4096


async def test_a_prompt_that_fits_only_without_the_cap_is_refused():
    llm, bodies = capturing_llm()
    prompt = [{"role": "user", "content": "word " * 2600}]  # fits 4096 - 512, not 4096 - 1024
    assert await llm.count_tokens("chat", prompt) > llm.input_budget("chat")
    with pytest.raises(ContextTooLarge):
        await llm.complete("chat", prompt, max_tokens=4096)
    assert bodies == []


def test_token_limits_in_route_params_are_rejected():
    with pytest.raises(ValueError, match="max_output_tokens"):
        ModelsConfig(routes={"a": {"base_url": "http://a.invalid/v1", "model": "m",
                                   "params": {"max_tokens": 9000}}}, tasks={"chat": ["a"]})


async def test_openai_reasoning_routes_send_max_completion_tokens():
    llm, bodies = capturing_llm(window=400000, output_tokens_param="max_completion_tokens")
    await llm.complete("chat", [{"role": "user", "content": "hello"}])
    assert bodies[0]["max_completion_tokens"] == 4096 and "max_tokens" not in bodies[0]


async def test_shortened_results_link_to_their_own_event_even_when_call_ids_repeat(tmp_path, memory):
    """Servers like llama.cpp reuse call ids (call_0 on every step); each result must point at its own event."""
    pages = iter(["OLD-PAGE " + "a" * 9000, "NEW-PAGE " + "b" * 9000])

    async def fetch(args, context):
        return ToolResult(next(pages))

    llm = Sized(call("read_web_page", url="https://old.example"), call("read_web_page", url="https://new.example"),
                respond("two"), respond("three"))
    llm.window = 9000  # both pages together do not fit, so fit cuts the first one inside the turn
    app = build_app(make_config(tmp_path), llm, memory)
    swap(app, "read_web_page", fetch)
    await say(app, "read both")
    await say(app, "and now?")
    context = ToolContext("telegram", "")
    inside = [m["content"] for m in llm.requests[2]["messages"] if m["role"] == "tool"]
    later = [m["content"] for m in llm.requests[3]["messages"] if m["role"] == "tool"]
    for results in (inside[:1], later):
        assert results
        for content in results:
            expected = content[:8]
            assert "read_full(source='tool_result', id=" in content
            event_id = int(content.split("read_full(source='tool_result', id=")[1].split(")")[0])
            full = await app.assistant.s.tools.call("read_full", {"source": "tool_result", "id": event_id}, context)
            assert expected in full.content, (expected, full.content[:120])
