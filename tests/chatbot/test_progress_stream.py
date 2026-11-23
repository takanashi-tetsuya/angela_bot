"""Real loopback HTTP/SSE transport; no external providers or fake HTTP layer."""
from __future__ import annotations

import asyncio
import json

import pytest

from services.core.chatbot.llm.engine import GenerationOptions, LLMConfig, Message
from services.core.chatbot.llm.progress_stream import ProgressStreamingEngine, ProgressStreamError, ProgressStreamTimeout


DONE = b"data: [DONE]\r\n\r\n"
USAGE = {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20}


def frame(*, content=None, reasoning=None, finish=None, usage=None, model="served-version", delta=None):
    if delta is None:
        delta = {"content": content, "reasoning_content": reasoning}
    value = {"id": "local-call", "model": model, "object": "chat.completion.chunk",
             "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    if usage is not None:
        value.update(choices=[], usage=usage)
    return ("data: " + json.dumps(value, ensure_ascii=False) + "\r\n\r\n").encode()


class Server:
    def __init__(self, schedule, *, await_disconnect=False):
        self.schedule, self.await_disconnect = schedule, await_disconnect
        self.requests, self.tasks = [], set()
        self.disconnected = asyncio.Event()

    async def __aenter__(self):
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        self.url = f"http://127.0.0.1:{self.server.sockets[0].getsockname()[1]}/v1"
        return self

    async def __aexit__(self, *args):
        self.server.close()
        await self.server.wait_closed()
        for task in list(self.tasks):
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def handle(self, reader, writer):
        task = asyncio.current_task()
        self.tasks.add(task)
        try:
            header = await reader.readuntil(b"\r\n\r\n")
            headers = dict(line.decode().split(":", 1) for line in header.split(b"\r\n")[1:] if b":" in line)
            size = int(next(value for key, value in headers.items() if key.casefold() == "content-length"))
            self.requests.append(json.loads(await reader.readexactly(size)))
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream; charset=utf-8\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n")
            await writer.drain()
            for delay, chunk in self.schedule:
                await asyncio.sleep(delay)
                writer.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                await writer.drain()
            if self.await_disconnect:
                await reader.read()
                self.disconnected.set()
            else:
                writer.write(b"0\r\n\r\n")
                await writer.drain()
        except (asyncio.CancelledError, ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass
            self.tasks.discard(task)


def engine(server, *, config_options=None, **kwargs):
    values = dict(provider="openai", model_name="requested-alias", api_key="local-secret-only",
                  base_url=server.url, timeout_seconds=.01)
    values.update(config_options or {})
    config = LLMConfig(**values)
    return ProgressStreamingEngine(config, **kwargs)


@pytest.fixture(autouse=True)
def loopback_without_proxy(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost,::1")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost,::1")


def test_continuing_stream_exceeds_initial_deadline_and_preserves_terminal_usage():
    async def check():
        schedule = [(0, frame(content="a"))] + [(.09, frame(content="b")) for _ in range(6)]
        schedule += [(0, frame(finish="stop")), (.02, frame(usage=USAGE)), (.01, DONE)]
        events = []
        async def observer(event, data):
            events.append((event, data))
        async with Server(schedule) as server:
            result = await engine(server, first_output_timeout=.4, idle_timeout=.25, observer=observer).generate_response(
                [Message(role="user", content="hello")], "system", request_options={"max_tokens": 2400})
            assert str(result) == "abbbbbb" and result.usage == USAGE
            assert result.finish_reason == "stop" and result.response_model == "served-version"
            assert result.model == "requested-alias"
            assert result.stream_stats["elapsed_seconds"] > .4
            assert result.stream_stats["progress_chunks"] == 7
            assert result.stream_stats["first_output_seconds"] < .4
            assert server.requests[0]["stream"] is True
            assert server.requests[0]["stream_options"] == {"include_usage": True}
            assert server.requests[0]["max_tokens"] == 2400
            assert len(server.requests) == 1
        assert [event for event, _ in events].count("begin") == 1
        assert [event for event, _ in events].count("end") == 1
        assert events[-1][1]["usage"] == USAGE
    asyncio.run(check())


@pytest.mark.parametrize("model_options", [False, True])
def test_explicit_none_removes_every_inherited_token_cap_on_wire_and_accepts_long_output(model_options):
    async def check():
        text = " token" * 1024
        usage = {"prompt_tokens": 12, "completion_tokens": 1024, "total_tokens": 1036}
        schedule = [(0, frame(content=text[:3000])), (0, frame(content=text[3000:])),
                    (0, frame(finish="stop")), (0, frame(usage=usage)), (0, DONE)]
        options = {"max_tokens": None, "temperature": 0, "enable_thinking": False,
                   "seed": 0, "extra_body": {"request_flag": False, "max_output_tokens": 99}}
        if model_options:
            options = GenerationOptions(**options)
        async with Server(schedule) as server:
            configured = engine(server, config_options={
                "max_tokens": 140, "enable_thinking": True,
                "extra_body": {"max_tokens": 120, "max_completion_tokens": 130,
                               "max_output_tokens": 140, "inherited_flag": False}})
            result = await configured.generate_response(
                [Message(role="user", content="hello")], request_options=options)
            assert result == text and len(result.split()) == 1024
            assert result.usage == usage
            assert result.stream_stats["content_characters"] == len(text)
            assert len(server.requests) == 1
            body = server.requests[0]
            assert not {"max_tokens", "max_completion_tokens", "max_output_tokens"} & body.keys()
            assert body["temperature"] == 0 and body["seed"] == 0
            assert body["enable_thinking"] is False
            assert body["request_flag"] is False and body["inherited_flag"] is False
            # The override is per request, never a None mutation of int config.
            assert configured.config.max_tokens == 140
            assert configured.config.extra_body["max_completion_tokens"] == 130
    asyncio.run(check())


@pytest.mark.parametrize("options,expected", [
    (None, 140), ({}, 140), (GenerationOptions(), 140),
    ({"max_tokens": 777}, 777), (GenerationOptions(max_tokens=777), 777),
])
def test_absent_cap_inherits_and_explicit_integer_is_preserved_on_wire(options, expected):
    async def check():
        schedule = [(0, frame(content="ok")), (0, frame(finish="stop")), (0, DONE)]
        async with Server(schedule) as server:
            configured = engine(server, config_options={"max_tokens": 140,
                "extra_body": {"max_completion_tokens": 900}})
            result = await configured.generate_response(
                [Message(role="user", content="hello")], request_options=options)
            assert result == "ok" and len(server.requests) == 1
            assert server.requests[0]["max_tokens"] == expected
            # Alias fields retain existing semantics unless None is explicit.
            assert server.requests[0]["max_completion_tokens"] == 900
            assert configured.config.max_tokens == 140
    asyncio.run(check())


@pytest.mark.parametrize("options", [
    {"max_tokens": 0}, GenerationOptions.model_construct(max_tokens=0),
    {"max_tokens": None, "unrecognized_option": True},
])
def test_request_options_are_validated_for_dicts_and_model_instances_before_http(options):
    async def check():
        async with Server([]) as server:
            with pytest.raises(ValueError):
                await engine(server).generate_response(
                    [Message(role="user", content="hello")], request_options=options)
            assert not server.requests
    asyncio.run(check())


def test_reasoning_characters_count_as_progress_but_are_not_returned_as_answer():
    async def check():
        schedule = [(0, frame(reasoning="想"))] + [(.07, frame(reasoning="想")) for _ in range(6)]
        schedule += [(0, frame(content="回答")), (0, frame(finish="stop")), (0, DONE)]
        async with Server(schedule) as server:
            result = await engine(server, first_output_timeout=.3, idle_timeout=.2).generate_response(
                [Message(role="user", content="hello")])
            assert result == "回答" and result.usage is None
            assert result.stream_stats["reasoning_characters"] == 7
            assert result.stream_stats["content_characters"] == 2
            assert result.stream_stats["elapsed_seconds"] > .3
    asyncio.run(check())


def test_heartbeat_and_empty_delta_never_extend_first_output_timeout():
    async def check():
        beats = [(.025, b": keep-alive\n\n"), (.025, frame(content=""))] * 15
        async with Server(beats) as server:
            with pytest.raises(ProgressStreamTimeout) as captured:
                await engine(server, first_output_timeout=.3, idle_timeout=.2).generate_response(
                    [Message(role="user", content="hello")])
            assert captured.value.kind == "first_output_timeout"
            assert captured.value.stream_stats["wire_bytes"] > 0
            assert captured.value.stream_stats["first_output_seconds"] is None
            assert len(server.requests) == 1
    asyncio.run(check())


@pytest.mark.parametrize("heartbeat", [False, True])
def test_midstream_inactivity_retains_partial_output_and_closes_without_retry(heartbeat):
    async def check():
        tail = [(.025, b": heartbeat\n\n")] * 20 if heartbeat else [(.5, frame(content="late"))]
        async with Server([(0, frame(content="partial")), *tail]) as server:
            with pytest.raises(ProgressStreamTimeout) as captured:
                await engine(server, first_output_timeout=.4, idle_timeout=.12).generate_response(
                    [Message(role="user", content="hello")])
            failure = captured.value
            assert failure.kind == "idle_timeout" and failure.partial_output == "partial"
            assert failure.stream_stats["progress_chunks"] == 1 and failure.usage is None
            assert "local-secret-only" not in str(failure)
            assert len(server.requests) == 1
    asyncio.run(check())


def test_utf8_json_and_crlf_may_split_across_wire_chunks():
    async def check():
        encoded = frame(content="中文🙂") + frame(finish="stop") + frame(usage=USAGE) + DONE
        # One-byte HTTP chunks exercise multibyte Unicode and delimiter splits.
        async with Server([(0, encoded[i:i + 1]) for i in range(len(encoded))]) as server:
            result = await engine(server, first_output_timeout=1, idle_timeout=1).generate_response(
                [Message(role="user", content="hello")])
            assert result == "中文🙂" and result.usage == USAGE
            assert result.stream_stats["content_characters"] == 3
            assert result.stream_stats["output_bytes"] == 10
    asyncio.run(check())


def test_cancellation_promptly_closes_stream_and_propagates():
    async def check():
        progress = asyncio.Event()
        events = []
        async def observer(event, data):
            events.append((event, data))
            if event == "progress":
                progress.set()
        async with Server([(0, frame(content="partial"))], await_disconnect=True) as server:
            task = asyncio.create_task(engine(server, observer=observer).generate_response(
                [Message(role="user", content="hello")]))
            await asyncio.wait_for(progress.wait(), 1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, .5)
            await asyncio.wait_for(server.disconnected.wait(), .5)
            assert len(server.requests) == 1
            assert events[-1][1]["status"] == "cancelled"
    asyncio.run(check())


@pytest.mark.parametrize("schedule,kind", [
    ([(0, frame(content="partial")), (0, frame(finish="stop"))], "truncated_stream"),
    ([(0, frame(content="partial")), (0, frame(finish="length")), (0, frame(usage=USAGE)), (0, DONE)], "non_stop_finish"),
    ([(0, b"data: {bad JSON}\n\n")], "malformed_frame"),
    ([(0, frame(delta={"tool_calls": [{"function": {"name": "never_run"}}]}))], "tool_calls"),
    ([(0, frame(content="a")), (0, frame(model="different-model", content="b"))], "changed_model"),
])
def test_truncated_nonstop_tool_and_malformed_streams_fail_closed(schedule, kind):
    async def check():
        async with Server(schedule) as server:
            with pytest.raises(ProgressStreamError) as captured:
                await engine(server, first_output_timeout=1, idle_timeout=1).generate_response(
                    [Message(role="user", content="hello")])
            assert captured.value.kind == kind and len(server.requests) == 1
            if kind == "non_stop_finish":
                assert captured.value.usage == USAGE
                assert captured.value.finish_reason == "length"
                assert captured.value.partial_output == "partial"
    asyncio.run(check())


def test_output_size_guard_and_no_legacy_total_deadline():
    async def check():
        async with Server([(0, frame(content="漢")), (0, frame(content="a"))]) as server:
            configured = engine(server, max_output_bytes=3, first_output_timeout=1, idle_timeout=1)
            with pytest.raises(ValueError, match="total deadline"):
                await configured.generate_response([Message(role="user", content="hello")], deadline_seconds=2)
            assert not server.requests
            with pytest.raises(ProgressStreamError) as captured:
                await configured.generate_response([Message(role="user", content="hello")])
            assert captured.value.kind == "output_limit"
            assert captured.value.partial_output == "漢" and len(server.requests) == 1
    asyncio.run(check())


def test_transport_exception_does_not_retain_authenticated_request_context():
    async def check():
        async with Server([]) as server:
            configured = engine(server, first_output_timeout=1, idle_timeout=1)
        # The local listener is closed: a real connection failure carries an
        # httpx request internally, which must not escape through __context__.
        with pytest.raises(ProgressStreamError) as captured:
            await configured.generate_response([Message(role="user", content="hello")])
        assert captured.value.kind == "transport_error"
        assert captured.value.__context__ is None and captured.value.__cause__ is None
        assert "local-secret-only" not in str(captured.value)
    asyncio.run(check())


@pytest.mark.parametrize("reported", ["openai/gpt-6.2-sol", "wrong-model"])
def test_sol_stream_pins_returned_model_and_preserves_effort(reported):
    from services.core.chatbot.llm.openrouter import SOL_MODEL

    async def check():
        packets = [(0, frame(model=reported, delta={"reasoning": "reason"})),
                   (0, frame(model=reported, content="reply", finish="stop")), (0, DONE)]
        async with Server(packets) as server:
            runner = engine(server, config_options={"model_name": SOL_MODEL,
                "extra_body": {"reasoning": {"effort": "low"}}, "temperature": .3, "top_p": 1})
            call = runner.generate_response([Message(role="user", content="hello")],
                request_options={"temperature": .2, "enable_thinking": False})
            if reported == SOL_MODEL:
                response = await call
                assert response == "reply" and response.stream_stats["reasoning_characters"] == 6
            else:
                with pytest.raises(ProgressStreamError, match="wrong_model"):
                    await call
            wire, = server.requests
            assert wire["reasoning"] == {"effort": "low"} and wire["provider"]["require_parameters"]
            assert not {"temperature", "top_p", "enable_thinking"} & wire.keys()
    asyncio.run(check())


def test_stalled_primary_leaves_time_for_streaming_backup_and_binds_its_model():
    from services.core.chatbot.llm.progress_stream import streaming_route
    async def check():
        async with Server([], await_disconnect=True) as primary, Server([
                (0, frame(content='{"decision":"allow"}', model="backup")),
                (0, frame(finish="stop", model="backup")), (0, DONE)]) as backup:
            configs = [engine(s, config_options={"model_name": label}).config
                       for s, label in ((primary, "preferred"), (backup, "backup"))]
            route = streaming_route(configs, total_timeout=1.5, first_output_timeout=60, idle_timeout=20)
            result = await asyncio.wait_for(route.generate_response([Message(role="user", content="review")]), 1.8)
            assert result.model == result.response_model == "backup" and result.finish_reason == "stop"
            assert str(result) == '{"decision":"allow"}'
            assert len(primary.requests) == len(backup.requests) == 1
    asyncio.run(check())


@pytest.mark.parametrize("value", ['{"decision":"block"}', '{"decision":"uncertain"}', 'invalid-json', None])
def test_qq_backup_does_not_retry_completed_verdict_or_partial_turn(value):
    from services.core.chatbot.qq_topic_review import QQTopicReviewer
    from services.core.chatbot.llm.progress_stream import streaming_route
    async def check():
        events = [(0, frame(content=value if value else '{"decision":"blo'))]
        if value is not None:
            events.extend([(0, frame(finish="stop")), (0, DONE)])
        async with Server(events) as primary, Server([(0, frame(content='{"decision":"allow"}')),
                (0, frame(finish="stop")), (0, DONE)]) as backup:
            route = streaming_route([engine(s).config for s in (primary, backup)],
                                    total_timeout=1.5, first_output_timeout=1, idle_timeout=1)
            assert not await QQTopicReviewer(route).allows(user_text="hi", reply_text="hello", history=[])
            assert len(primary.requests) == 1 and not backup.requests
    asyncio.run(check())


def test_streaming_backup_cannot_reinterpret_bad_model_or_protocol_or_user_cancellation():
    from services.core.chatbot.llm.progress_stream import streaming_route
    async def check():
        messages = [Message(role="user", content="check")]
        async with Server([(0, frame(content="invalid model", model="different"))]) as primary, Server([]) as backup:
            route = streaming_route([engine(s, config_options={"require_response_model": True}).config
                                     for s in (primary, backup)],
                                    total_timeout=1.5, first_output_timeout=1, idle_timeout=1)
            with pytest.raises(ProgressStreamError, match="wrong_model"):
                await route.generate_response(messages)
            assert not backup.requests
        async with Server([], await_disconnect=True) as waiting, Server([]) as backup:
            route = streaming_route([engine(s).config for s in (waiting, backup)],
                                    total_timeout=10, first_output_timeout=10, idle_timeout=10)
            task = asyncio.create_task(route.generate_response(messages))
            async with asyncio.timeout(1):
                while not waiting.requests:
                    await asyncio.sleep(.005)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not backup.requests
    asyncio.run(check())


@pytest.mark.parametrize("task", ["social", "qq"])
def test_application_factories_use_the_lightweight_fallback_after_an_empty_disconnect(task, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from services.core.chatbot.qq_topic_review import EngineFactory, QQTopicReviewer
    from services.core.plugin_manager import load_psychology
    from packages.protocol.contracts.memory import RetrievedMemory
    from services.core.chatbot.conversation import ChatTurn

    async def check():
        answer = '{"hint":"","refs":[]}' if task == "social" else '{"decision":"allow"}'
        async with Server([]) as primary, Server([(0, frame(content=answer)),
                (0, frame(finish="stop")), (0, DONE)]) as backup:
            models = SimpleNamespace(configs=[engine(s).config for s in (primary, backup)])
            if task == "social":
                monkeypatch.setenv("AEVNEMA_SOCIAL_REASONING", "true")
                plugin = load_psychology(models, tmp_path / "state.sqlite")
                try:
                    result = await plugin.reasoner.plan(
                        messages=[ChatTurn("user", "hello")], memory=RetrievedMemory("", {}))
                    assert result.status == "ready"
                finally:
                    plugin.close()
            else:
                def get_models(name):
                    assert name == "chat_fast"
                    return models
                monkeypatch.setattr(EngineFactory, "create", get_models)
                assert await QQTopicReviewer().allows(user_text="hi", reply_text="hello", history=[])
            assert len(primary.requests) == len(backup.requests) == 1
            assert primary.requests[0]["messages"] == backup.requests[0]["messages"]
    asyncio.run(check())
