"""SSE streaming helper for local OpenAI-compatible servers (llama-server).

Using ``stream: true`` over an open ``httpx.AsyncClient.stream`` connection ensures
that foreground preemption (``asyncio.CancelledError``) or client timeouts close
the TCP socket immediately so single-slot (``-np 1``) servers abort generation on
the next token instead of head-of-line blocking subsequent requests.

Responses with non-SSE ``application/json`` content types (including test
``httpx.MockTransport`` fixtures) are parsed transparently as standard JSON.
"""
from __future__ import annotations

import ipaddress
import json
from typing import Any
from urllib.parse import urlsplit

import httpx


def is_loopback_http(url: str) -> bool:
    """Return True iff *url* targets an HTTP loopback address (localhost / 127.0.0.1 / ::1)."""
    try:
        parsed = urlsplit(str(url or ""))
    except ValueError:
        return False
    if parsed.scheme != "http" or not parsed.hostname:
        return False
    host = parsed.hostname.casefold()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class CollectedChatResponse:
    """Minimal ``httpx.Response``-compatible wrapper around a collected SSE/JSON body."""

    def __init__(self, payload: dict[str, Any], *, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return self._payload


async def collect_sse_chat_completion(response: httpx.Response) -> dict[str, Any]:
    """Assemble OpenAI-compatible SSE chat completion chunks into one standard JSON body."""
    model = ""
    usage: Any = None
    finish_reason = ""
    role = "assistant"
    content_parts: list[str] = []
    refusal_parts: list[str] = []
    tool_calls_by_index: dict[int, dict[str, Any]] = {}

    async for raw_line in response.aiter_lines():
        line = raw_line.strip()
        if not line or line.startswith(":") or not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data:
            continue
        if data == "[DONE]":
            break
        chunk = json.loads(data)
        if not isinstance(chunk, dict):
            continue
        if chunk.get("model"):
            model = str(chunk["model"])
        if chunk.get("usage") is not None:
            usage = chunk["usage"]
        choices = chunk.get("choices")
        if not isinstance(choices, list) or not choices:
            continue
        choice = choices[0]
        if not isinstance(choice, dict):
            continue
        if choice.get("finish_reason"):
            finish_reason = str(choice["finish_reason"])
        delta = choice.get("delta")
        if not isinstance(delta, dict):
            continue
        if delta.get("role"):
            role = str(delta["role"])
        delta_content = delta.get("content")
        if isinstance(delta_content, str):
            content_parts.append(delta_content)
        delta_refusal = delta.get("refusal")
        if isinstance(delta_refusal, str):
            refusal_parts.append(delta_refusal)
        delta_calls = delta.get("tool_calls")
        if isinstance(delta_calls, list):
            for tc in delta_calls:
                if not isinstance(tc, dict):
                    continue
                idx = tc.get("index")
                if not isinstance(idx, int):
                    idx = len(tool_calls_by_index)
                slot = tool_calls_by_index.setdefault(
                    idx,
                    {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                )
                if tc.get("id"):
                    slot["id"] = str(tc["id"])
                if tc.get("type"):
                    slot["type"] = str(tc["type"])
                fn = tc.get("function")
                if isinstance(fn, dict):
                    if fn.get("name"):
                        slot["function"]["name"] += str(fn["name"])
                    if fn.get("arguments"):
                        slot["function"]["arguments"] += str(fn["arguments"])

    message: dict[str, Any] = {
        "role": role,
        "content": "".join(content_parts) if content_parts else (None if tool_calls_by_index else ""),
    }
    if refusal_parts:
        message["refusal"] = "".join(refusal_parts)
    if tool_calls_by_index:
        message["tool_calls"] = [tool_calls_by_index[idx] for idx in sorted(tool_calls_by_index)]

    body: dict[str, Any] = {
        "model": model,
        "choices": [
            {
                "index": 0,
                "finish_reason": finish_reason,
                "message": message,
            }
        ],
    }
    if usage is not None:
        body["usage"] = usage
    return body


async def post_chat_completion(
    client: httpx.AsyncClient,
    url: str,
    *,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout: Any = None,
    stream: bool | None = None,
) -> dict[str, Any]:
    """POST a chat completion request, streaming over SSE by default for loopback endpoints.

    If the server returns ``text/event-stream``, chunks are accumulated until ``[DONE]``.
    If the server returns ``application/json``, the body is decoded directly.
    """
    use_stream = is_loopback_http(url) if stream is None else bool(stream)
    wire = dict(payload)
    if use_stream:
        wire["stream"] = True
        wire.setdefault("stream_options", {"include_usage": True})
    kwargs: dict[str, Any] = {"json": wire, "headers": headers}
    if timeout is not None:
        kwargs["timeout"] = timeout

    async with client.stream("POST", url, **kwargs) as response:
        if response.status_code >= 400:
            await response.aread()
            response.raise_for_status()
        content_type = (response.headers.get("content-type") or "").casefold()
        if "text/event-stream" in content_type:
            return await collect_sse_chat_completion(response)
        await response.aread()
        return response.json()
