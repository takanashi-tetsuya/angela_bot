import json

import httpx
import pytest

from angela.config import ModelsConfig
from angela.llm import LLM, LLMError

CONFIG = ModelsConfig(
    routes={"a": {"base_url": "http://a.invalid/v1", "model": "first", "api_key_env": "TEST_KEY"},
            "b": {"base_url": "http://b.invalid/v1", "model": "second", "params": {"top_p": 0.9}}},
    tasks={"chat": ["a", "b"]},
)


def transport(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_falls_back_and_parses_tool_calls(monkeypatch):
    monkeypatch.setenv("TEST_KEY", "k")
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append((request.url.host, request.headers.get("authorization"), body))
        if request.url.host == "a.invalid":
            return httpx.Response(503, text="busy")
        return httpx.Response(200, json={"choices": [{"message": {"content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "respond", "arguments": '{"text": "やあ"}'}}]}}]})

    llm = LLM(CONFIG, transport(handler))
    completion = await llm.complete("chat", [{"role": "user", "content": "hi"}], tools=[{"type": "function"}])
    assert [host for host, _, _ in seen] == ["a.invalid", "b.invalid"]
    assert seen[0][1] == "Bearer k" and seen[1][1] is None
    assert seen[1][2]["top_p"] == 0.9 and seen[1][2]["tools"]
    assert completion.route == "second"
    assert completion.tool_calls[0].arguments == {"text": "やあ"}


async def test_all_routes_failing_raises():
    llm = LLM(CONFIG, transport(lambda request: httpx.Response(500)))
    with pytest.raises(LLMError):
        await llm.complete("chat", [])


async def test_complete_json_reads_fenced_output():
    def handler(request):
        return httpx.Response(200, json={"choices": [{"message": {"content": '```json\n{"outcome": "allow"}\n```'}}]})

    llm = LLM(CONFIG, transport(handler))
    assert await llm.complete_json("chat", [], {"type": "object"}) == {"outcome": "allow"}
