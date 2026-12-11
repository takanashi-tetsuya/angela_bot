import json
import logging

import httpx

from angela.config import ModelsConfig
from angela.infra.logging import ConsoleFormatter, log_request
from angela.llm import LLM


def test_color_is_confined_to_the_console():
    record = logging.makeLogRecord({"name": "angela.test", "msg": "ok", "levelname": "WARNING"})
    assert "\033[33mWARNING" in ConsoleFormatter(True).format(record)
    assert "\033[" not in ConsoleFormatter(False).format(record)
    assert record.name == "angela.test" and record.levelname == "WARNING"


async def test_model_logs_match_tokenizer_and_every_wire_body(monkeypatch, caplog):
    monkeypatch.setenv("TEST_KEY", "secret-header")
    caplog.set_level(logging.INFO, "angela.api")
    captured = []

    def respond(request):
        captured.append(json.loads(request.content))
        if request.url.path == "/tokenize":
            return httpx.Response(200, json={"tokens": [1]})
        if request.url.host == "a.invalid":
            return httpx.Response(503, text="busy")
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    config = ModelsConfig(routes={
        "a": {"model": "a", "base_url": "https://a.invalid", "api_key_env": "TEST_KEY",
              "tokenize_url": "https://a.invalid/tokenize"},
        "b": {"model": "b", "base_url": "https://b.invalid", "params": {"top_p": 0.73}},
    }, tasks={"chat": ["a", "b"]})
    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    llm = LLM(config, client, log_requests=True)
    try:
        await llm.complete("chat", [{"role": "system", "content": "日本語" * 6000, "_id": "private-tag"},
                                    {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]}],
                           tools=[{"type": "function", "function": {"name": "respond"}}],
                           json_schema={"type": "object"}, max_tokens=999)
    finally:
        await llm.close()
    bodies = [json.loads(r.getMessage().split("\n", 1)[1]) for r in caplog.records if r.name == "angela.api"]
    assert len(bodies) == 3 and bodies == captured
    assert "日本語" in caplog.text and "secret-header" not in caplog.text and "private-tag" not in caplog.text


def test_request_logs_exclude_credentials_and_query(caplog):
    caplog.set_level(logging.INFO, "angela.api")
    log_request(httpx.Request("POST", "https://host.invalid/embeddings?key=hidden",
                              headers={"Authorization": "Bearer hidden-key"}, json={
                                  "input": ["hello"], "api_key": "hidden-key", "extra": {"password": "hidden"}}))
    assert "hidden" not in caplog.text and "hello" in caplog.text
