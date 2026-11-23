"""One text-only SSE call with first-output and output-inactivity deadlines.

SiliconFlow documents content/reasoning_content deltas and a [DONE] terminal:
https://docs.siliconflow.cn/docs/userguide/capabilities/stream-mode
https://github.com/siliconflow-inc/siliconflow-api/blob/main/openapi.yaml
No elapsed-total deadline, retries, fallback, worker threads or content logging.
"""
from __future__ import annotations

import asyncio
import codecs
from copy import deepcopy
import inspect
import json
import math
from urllib.parse import urlsplit

import httpx

from .codex_cli import CodexError
from .engine import GenerationOptions, GenerationText
from .openrouter import SOL_MODEL, prepare_sol_request
from .openai_models import matches_response_model, prepare_chat_request


class ProgressStreamError(RuntimeError):
    def __init__(self, kind, *, partial_output="", stream_stats=None, usage=None,
                 response_model=None, finish_reason=None):
        # Never include provider bodies, request headers, endpoint or credentials.
        super().__init__("streaming generation failed: " + kind)
        self.kind, self.partial_output = kind, partial_output
        self.stream_stats = deepcopy(stream_stats or {})
        self.usage, self.response_model = deepcopy(usage), response_model
        self.finish_reason = finish_reason


class ProgressStreamTimeout(ProgressStreamError, TimeoutError):
    pass


class _SSE:
    """Incremental strict UTF-8 and SSE lines, including split CRLF boundaries."""
    def __init__(self, limit):
        self.decoder = codecs.getincrementaldecoder("utf-8")("strict")
        self.buffer, self.data, self.limit = "", [], limit

    def feed(self, chunk):
        self.buffer += self.decoder.decode(chunk)
        while True:
            boundaries = [position for delimiter in ("\r", "\n")
                          if (position := self.buffer.find(delimiter)) >= 0]
            if not boundaries:
                if len(self.buffer) > self.limit:
                    raise ValueError("frame limit")
                return
            position = min(boundaries)
            if self.buffer[position] == "\r" and position + 1 == len(self.buffer):
                return
            line = self.buffer[:position]
            width = 2 if self.buffer[position:position + 2] == "\r\n" else 1
            self.buffer = self.buffer[position + width:]
            if not line:
                if self.data:
                    yield "\n".join(self.data)
                    self.data.clear()
            elif line.startswith("data:"):
                value = line[5:]
                self.data.append(value[1:] if value.startswith(" ") else value)
                if sum(map(len, self.data)) > self.limit:
                    raise ValueError("frame limit")
            # SSE comments, retry, id and event fields do not advance generation.

    def finish(self):
        self.decoder.decode(b"", final=True)


def _parse_json(value):
    def pairs(items):
        result = {}
        for key, item in items:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = item
        return result
    return json.loads(value, object_pairs_hook=pairs,
                      parse_constant=lambda _: (_ for _ in ()).throw(ValueError("nonfinite JSON")))


class ProgressStreamingEngine:
    progress_streaming = True

    def __init__(self, config, *, first_output_timeout=60, idle_timeout=20,
                 max_output_bytes=1_048_576, observer=None):
        if config.provider.lower() not in {"openai", "codex_cli"}:
            raise ValueError("progress streaming requires an OpenAI-compatible or Codex CLI provider")
        for duration in (first_output_timeout, idle_timeout):
            if isinstance(duration, bool) or not math.isfinite(duration) or duration <= 0:
                raise ValueError("stream inactivity limits must be finite and positive")
        if type(max_output_bytes) is not int or not 1 <= max_output_bytes <= 16_777_216:
            raise ValueError("output byte limit must be in [1, 16777216]")
        self.config = config
        self.first_output_timeout, self.idle_timeout = float(first_output_timeout), float(idle_timeout)
        self.max_output_bytes, self.observer = max_output_bytes, observer

    def _request(self, messages, system_prompt, request_options):
        # None explicitly supplied for this one field means provider-default
        # output length. An omitted field still inherits the configured cap.
        # Normalize before with_options so the int-typed LLMConfig never holds
        # None, and validate model instances as well as mapping inputs.
        options = None
        omit_token_cap = False
        if request_options is not None:
            raw_options = (request_options.model_dump(exclude_unset=True)
                           if isinstance(request_options, GenerationOptions) else request_options)
            options = GenerationOptions.model_validate(raw_options).model_dump(exclude_unset=True)
            omit_token_cap = "max_tokens" in options and options["max_tokens"] is None
            if omit_token_cap:
                options.pop("max_tokens")
        config = self.config.with_options(options)
        extra = dict(config.extra_body)
        if omit_token_cap:
            for key in ("max_tokens", "max_completion_tokens", "max_output_tokens"):
                extra.pop(key, None)
        if any(extra.get(key) for key in ("tools", "tool_choice", "functions", "function_call")):
            raise ValueError("streaming planner is text-only")
        if extra.get("n", 1) != 1:
            raise ValueError("streaming planner requires exactly one completion")
        rendered = [{"role": message.role, "content": message.content} for message in messages]
        if system_prompt:
            rendered.insert(0, {"role": "system", "content": system_prompt})
        payload = dict(extra)
        payload.update(model=config.model_name, messages=rendered, stream=True,
                       stream_options={"include_usage": True}, temperature=config.temperature)
        if not omit_token_cap:
            payload["max_tokens"] = config.max_tokens
        for key in ("top_p", "seed", "presence_penalty", "frequency_penalty", "stop", "response_format",
                    "top_k", "enable_thinking", "thinking_budget"):
            value = getattr(config, key)
            if value is not None:
                payload[key] = value
        if config.model_name == SOL_MODEL:
            payload = prepare_sol_request(payload)
        endpoint = (config.base_url or "https://api.openai.com/v1").rstrip("/")
        payload = prepare_chat_request(payload, base_url=endpoint, reasoning_effort=config.reasoning_effort)
        parsed = urlsplit(endpoint)
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("stream endpoint must not contain credentials, query or fragment")
        if parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}):
            raise ValueError("stream endpoint requires HTTPS or local loopback HTTP")
        return config, endpoint + "/chat/completions", payload

    async def generate_response(self, messages, system_prompt=None, request_options=None,
                                task_context="", **kwargs):
        # Legacy callers must not silently reintroduce an elapsed-total deadline.
        if kwargs.get("deadline_seconds") is not None:
            raise ValueError("progress streaming does not accept a total deadline")
        codex = self.config.provider.lower() == "codex_cli"
        if codex:
            config = self.config.with_options(request_options)
        else:
            config, endpoint, payload = self._request(messages, system_prompt, request_options)
        loop = asyncio.get_running_loop()
        started, last_progress = loop.time(), None
        content, usage, model, finish_reason, response_id = [], None, None, None, None
        state = {"first_output_seconds": None, "first_byte_seconds": None,
                 "headers_received_seconds": None, "last_output_seconds": None,
                 "max_idle_seconds": 0.0, "content_characters": 0, "reasoning_characters": 0,
                 "progress_chunks": 0, "content_chunks": 0, "reasoning_chunks": 0,
                 "sse_events": 0, "wire_bytes": 0, "output_bytes": 0}
        began = False

        def snapshot():
            now = loop.time()
            result = dict(state, elapsed_seconds=now - started)
            if last_progress is not None:
                result["max_idle_seconds"] = max(result["max_idle_seconds"], now - last_progress)
            return result

        def error(kind):
            cls = ProgressStreamTimeout if kind in {"first_output_timeout", "idle_timeout"} else ProgressStreamError
            return cls(kind, partial_output="".join(content), stream_stats=snapshot(),
                       usage=usage, response_model=model, finish_reason=finish_reason)

        async def notify(event, data):
            if self.observer is not None:
                try:
                    waiting = self.observer(event, deepcopy(data))
                    if inspect.isawaitable(waiting):
                        await waiting
                except asyncio.CancelledError:
                    raise
                except Exception:
                    raise error("observer_error") from None

        async def ending(status, kind=None):
            await notify("end", {"status": status, "error_kind": kind,
                "requested_model": config.model_name, "response_model": model,
                "finish_reason": finish_reason, "usage": usage,
                "response_text": "".join(content), "stream_stats": snapshot()})

        async def consume_codex():
            from .codex_cli import generate
            nonlocal last_progress, usage, model, finish_reason
            async with asyncio.timeout_at(started + self.first_output_timeout) as deadline:
                async def progress(kind, text):
                    nonlocal last_progress
                    now = loop.time()
                    if last_progress is None:
                        state["first_output_seconds"] = now - started
                    else:
                        state["max_idle_seconds"] = max(state["max_idle_seconds"], now - last_progress)
                    last_progress = now
                    state["last_output_seconds"] = now - started
                    state["progress_chunks"] += 1
                    key = "reasoning" if kind == "reasoning" else "content"
                    state[key + "_chunks"] += 1
                    state[key + "_characters"] += len(text)
                    state["output_bytes"] += len(text.encode())
                    deadline.reschedule(now + self.idle_timeout)
                    # Completed CLI items can contain a JSON envelope or hidden
                    # reasoning. Expose only the validated answer at completion.
                    await notify("progress", {"content_delta": "", "stream_stats": snapshot()})

                result = await generate(
                    messages=[{"role": turn.role, "content": turn.content} for turn in messages],
                    system_prompt=system_prompt,
                    model=config.model_name, reasoning_effort=config.reasoning_effort,
                    codex_path=config.codex_path, response_format=config.response_format,
                    timeout_seconds=None, max_output_bytes=self.max_output_bytes, progress=progress,
                )
                content.append(result.text)
                usage, model, finish_reason = result.usage, result.observed_model, "stop"

        async def consume():
            nonlocal last_progress, usage, model, finish_reason, response_id
            parser = _SSE(max(4096, self.max_output_bytes * 2))
            async with asyncio.timeout_at(started + self.first_output_timeout) as deadline:
                async with httpx.AsyncClient(timeout=None, follow_redirects=False) as client:
                    async with client.stream("POST", endpoint,
                            headers={"Authorization": "Bearer " + config.api_key, "Content-Type": "application/json"},
                            json=payload) as response:
                        state["headers_received_seconds"] = loop.time() - started
                        if response.status_code >= 300:
                            raise error("http_status_" + str(response.status_code))
                        if response.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "text/event-stream":
                            raise error("invalid_content_type")
                        async for chunk in response.aiter_bytes():
                            if not chunk:
                                continue
                            if state["first_byte_seconds"] is None:
                                state["first_byte_seconds"] = loop.time() - started
                            state["wire_bytes"] += len(chunk)
                            if state["wire_bytes"] > max(65536, self.max_output_bytes * 32):
                                raise error("wire_limit")
                            for event in parser.feed(chunk):
                                state["sse_events"] += 1
                                if not event.strip():
                                    continue
                                if event.strip() == "[DONE]":
                                    if (config.model_name == SOL_MODEL or config.require_response_model) and not matches_response_model(
                                            config.model_name, model, base_url=config.base_url):
                                        raise error("wrong_model")
                                    if finish_reason != "stop":
                                        raise error("non_stop_finish" if finish_reason else "missing_finish")
                                    if not "".join(content).strip():
                                        raise error("empty_output")
                                    return
                                body = _parse_json(event)
                                if not isinstance(body, dict):
                                    raise error("malformed_frame")
                                if body.get("error") is not None:
                                    raise error("provider_error")
                                if body.get("object") not in (None, "chat.completion.chunk"):
                                    raise error("malformed_frame")
                                incoming_model = body.get("model")
                                if incoming_model is not None:
                                    if not isinstance(incoming_model, str) or not incoming_model:
                                        raise error("malformed_frame")
                                    if (config.model_name == SOL_MODEL or config.require_response_model) and not matches_response_model(
                                            config.model_name, incoming_model, base_url=config.base_url):
                                        raise error("wrong_model")
                                    if model is not None and incoming_model != model:
                                        raise error("changed_model")
                                    model = incoming_model
                                incoming_id = body.get("id")
                                if incoming_id:
                                    if not isinstance(incoming_id, str) or response_id not in (None, incoming_id):
                                        raise error("changed_response_id")
                                    response_id = incoming_id
                                if body.get("usage") is not None:
                                    incoming_usage = body["usage"]
                                    if not isinstance(incoming_usage, dict):
                                        raise error("malformed_usage")
                                    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                                        if key in incoming_usage and (type(incoming_usage[key]) is not int or incoming_usage[key] < 0):
                                            raise error("malformed_usage")
                                    usage = deepcopy(incoming_usage)
                                choices = body.get("choices")
                                if not isinstance(choices, list) or len(choices) > 1:
                                    raise error("malformed_frame")
                                if not choices:
                                    continue
                                choice = choices[0]
                                if not isinstance(choice, dict) or type(choice.get("index")) is not int or choice["index"] != 0:
                                    raise error("malformed_frame")
                                delta = choice.get("delta")
                                if not isinstance(delta, dict):
                                    raise error("malformed_frame")
                                if delta.get("tool_calls") or delta.get("function_call") or body.get("tool_calls"):
                                    raise error("tool_calls")
                                if delta.get("role") not in (None, "assistant"):
                                    raise error("malformed_frame")
                                text, reasoning = delta.get("content"), delta.get("reasoning_content")
                                if config.model_name == SOL_MODEL and reasoning is None:
                                    reasoning = delta.get("reasoning")
                                if any(value is not None and not isinstance(value, str) for value in (text, reasoning)):
                                    raise error("malformed_frame")
                                if text or reasoning:
                                    if finish_reason is not None:
                                        raise error("content_after_finish")
                                    now = loop.time()
                                    if last_progress is None:
                                        state["first_output_seconds"] = now - started
                                    else:
                                        state["max_idle_seconds"] = max(state["max_idle_seconds"], now - last_progress)
                                    last_progress = now
                                    state["last_output_seconds"] = now - started
                                    state["progress_chunks"] += 1
                                    for value, key in ((text, "content"), (reasoning, "reasoning")):
                                        if value:
                                            state[key + "_characters"] += len(value)
                                            state[key + "_chunks"] += 1
                                            state["output_bytes"] += len(value.encode("utf-8"))
                                    if state["output_bytes"] > self.max_output_bytes:
                                        raise error("output_limit")
                                    if text:
                                        content.append(text)
                                    deadline.reschedule(now + self.idle_timeout)
                                    await notify("progress", {"content_delta": text or "", "stream_stats": snapshot()})
                                incoming_finish = choice.get("finish_reason")
                                if incoming_finish is not None:
                                    if not isinstance(incoming_finish, str) or finish_reason not in (None, incoming_finish):
                                        raise error("malformed_frame")
                                    finish_reason = incoming_finish
                        parser.finish()
                        raise error("truncated_stream")

        failure = None
        try:
            await notify("begin", {"status": "started", "requested_model": config.model_name,
                "task_context": task_context, "first_output_timeout": self.first_output_timeout,
                "idle_timeout": self.idle_timeout})
            began = True
            if codex:
                await consume_codex()
            else:
                await consume()
        except asyncio.CancelledError:
            if began:
                try:
                    await ending("cancelled", "cancelled")
                except Exception:
                    pass
            raise
        except Exception as exc:
            if isinstance(exc, ProgressStreamError):
                failure = exc
            elif isinstance(exc, TimeoutError):
                failure = error("idle_timeout" if last_progress is not None else "first_output_timeout")
            elif isinstance(exc, CodexError):
                failure = error("invalid_codex_turn")
            elif isinstance(exc, UnicodeError):
                failure = error("malformed_utf8")
            elif isinstance(exc, (ValueError, TypeError, KeyError)):
                failure = error("malformed_frame")
            else:
                failure = error("transport_error")
            if began:
                try:
                    await ending("error", failure.kind)
                except Exception:
                    pass
        if failure is None:
            try:
                await ending("completed")
            except ProgressStreamError as observer_failure:
                failure = observer_failure
        if failure is not None:
            # Raising outside the handler also drops the suppressed original
            # httpx exception, whose request object may retain auth headers.
            failure.__context__ = None
            failure.__cause__ = None
            raise failure from None
        result = GenerationText("".join(content), finish_reason=finish_reason, usage=usage, model=config.model_name)
        result.stream_stats, result.response_model = snapshot(), model
        return result


def _can_switch_provider(error: ProgressStreamError) -> bool:
    # A completion, refusal, malformed verdict, model mismatch or any partial
    # generation belongs to its original attempt. Never ask again for a verdict.
    if error.partial_output or error.finish_reason is not None or error.stream_stats.get("progress_chunks"):
        return False
    if error.kind.startswith("http_status_"):
        status = error.kind.removeprefix("http_status_")
        return status in {"401", "404", "408", "425", "429"} or (status.isdigit() and 500 <= int(status) <= 599)
    return error.kind in {"first_output_timeout", "transport_error", "truncated_stream"}


class _ProgressFallback:
    progress_streaming = True

    def __init__(self, configs, total_timeout, options):
        self.configs = configs
        self.total_timeout = total_timeout
        self.options = options

    async def generate_response(self, *args, **kwargs):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.total_timeout
        async with asyncio.timeout_at(deadline):
            for index, config in enumerate(self.configs):
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise TimeoutError("stream route deadline expired")
                first_output = min(self.options["first_output_timeout"], remaining / (len(self.configs) - index))
                engine = ProgressStreamingEngine(config, **dict(self.options, first_output_timeout=first_output))
                try:
                    return await engine.generate_response(*args, **kwargs)
                except ProgressStreamError as exc:
                    if index + 1 == len(self.configs) or not _can_switch_provider(exc):
                        raise


def streaming_route(configs, *, total_timeout, **options):
    """Keep the single-model contract; share one finite time budget across distinct configured models."""
    if not math.isfinite(total_timeout) or total_timeout <= 0 or not configs:
        raise ValueError("streaming route needs a model and a positive finite budget")
    distinct = []
    for config in configs:
        if config not in distinct:
            distinct.append(config)
    if len(distinct) == 1:
        return ProgressStreamingEngine(distinct[0], **options)
    return _ProgressFallback(distinct, total_timeout, options)
