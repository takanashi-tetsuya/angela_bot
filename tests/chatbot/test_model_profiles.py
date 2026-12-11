import asyncio
import json
from pathlib import Path
import tomllib
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from services.core.chatbot import settings
from services.core.chatbot.config.model_settings import model_routes
from services.core.chatbot.llm import engine as llm
from services.mind.local_text import load_route


@pytest.fixture
def profile_home(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(llm, "PROJECT_ROOT", tmp_path)
    for name in ("MODEL_CONFIG_PATH", "OPENAI_API_KEY", "GATEWAY_API_KEY", "LOCAL_LLM_API_KEY",
                 "SILICONFLOW_API_KEY", "AEVNEMA_CREDENTIAL_CONFIG", "AEVNEMA_CREDENTIAL_PROVIDER",
                 "PYTHON_DOTENV_DISABLED"):
        # Record initially absent variables too: load_dotenv may add them during the test.
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    return tmp_path


def test_auto_needs_default_provider_key_or_explicit_profile(profile_home):
    dotenv = profile_home / ".env"
    dotenv.write_text("SILICONFLOW_API_KEY=mock-siliconflow\n")
    assert not settings.has_chat_configuration()
    dotenv.write_text("OPENAI_API_KEY=mock-openai\n")
    assert settings.has_chat_configuration()
    dotenv.write_text("MODEL_CONFIG_PATH=config/siliconflow_deepseek.toml\n")
    assert settings.has_chat_configuration()


def write_profile(home: Path, contents: str):
    (home / "config.toml").write_text('schema_version = 1\n[models]\nmode = "configured"\nprofile = "models.toml"\n')
    path = home / "models.toml"
    path.write_text(contents)
    return path


def fake_http(monkeypatch, handler):
    client = httpx.AsyncClient
    monkeypatch.setattr(llm.httpx, "AsyncClient",
                        lambda **options: client(transport=httpx.MockTransport(handler), **options))


def completion(model):
    return httpx.Response(200, json={"model": model, "choices": [
        {"message": {"content": "model reply"}, "finish_reason": "stop"}]})


@pytest.mark.parametrize("primary_status", [200, 429, 503])
def test_default_openai_pair_reads_key_from_dotenv_and_falls_back(profile_home, monkeypatch, primary_status):
    (profile_home / ".env").write_text("OPENAI_API_KEY=mock-openai\n")
    calls = []

    def handle(request):
        body = json.loads(request.content)
        model = body["model"]
        calls.append(model)
        assert str(request.url) == "https://api.openai.com/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer mock-openai"
        assert body["messages"] == [{"role": "system", "content": "policy"},
                                    {"role": "user", "content": "hello"}]
        assert body["max_completion_tokens"] == 256 and "max_tokens" not in body
        assert body["reasoning_effort"] == "none" and body["temperature"] == 0.7
        if model == "gpt-5.4" and primary_status != 200:
            return httpx.Response(primary_status, json={})
        return completion({"gpt-5.4": "gpt-5.4-2026-03-05",
                           "gpt-5.4-mini": "gpt-5.4-mini-2026-03-17"}[model])

    fake_http(monkeypatch, handle)
    engine = llm.EngineFactory.create("chat")
    expected_route = ["gpt-5.4", "gpt-5.4-mini"]
    for task in ("chat", "chat_fast", "vision", "extract"):
        assert [route.model_name for route in llm.EngineFactory.create(task).configs] == expected_route
    assert engine.max_retries == 1 and "mock-openai" not in str(engine.describe())
    reply = asyncio.run(engine.generate_response([llm.Message(role="user", content="hello")],
                                                 "policy", request_options={"max_tokens": 256}))
    assert reply == "model reply"
    assert calls == (expected_route[:1] if primary_status == 200 else expected_route)


MIXED = """
[runtime]
async_http = true
max_retries = 1

[defaults]
temperature = 0.7
max_tokens = 1000
extra_body = { global_flag = true }

[providers.openai]
protocol = "openai"
base_url = "https://api.openai.com/v1"
api_key_env = "OPENAI_API_KEY"

[providers.gateway]
protocol = "openai"
base_url = "https://gateway.example/v1/"
api_key_env = "GATEWAY_API_KEY"
temperature = 0.3
extra_body = { vendor_flag = true, choose = "provider" }

[task_defaults.chat]
temperature = 0.2
extra_body = { choose = "task" }

[[engines.chat]]
provider = "openai"
model = "gpt-5.4"

[[engines.chat]]
provider = "gateway"
model = "vendor-model"
timeout_seconds = 10
max_tokens = 128
extra_body = { choose = "route" }
"""


def test_named_gateway_can_fallback_with_its_own_key_parameters_and_protocol(profile_home, monkeypatch):
    write_profile(profile_home, MIXED)
    (profile_home / ".env").write_text("OPENAI_API_KEY=mock-openai\nGATEWAY_API_KEY=mock-gateway\n")
    calls = []

    def handle(request):
        body = json.loads(request.content)
        calls.append(body["model"])
        assert body["temperature"] == 0.2 and body["global_flag"] is True
        if request.url.host == "api.openai.com":
            assert request.headers["authorization"] == "Bearer mock-openai"
            assert body["choose"] == "task" and "vendor_flag" not in body
            return httpx.Response(429, json={})
        assert str(request.url) == "https://gateway.example/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer mock-gateway"
        assert body["max_tokens"] == 128 and "max_completion_tokens" not in body
        assert "reasoning_effort" not in body
        assert body["vendor_flag"] is True and body["choose"] == "route"
        return completion("vendor-model")

    fake_http(monkeypatch, handle)
    engine = llm.EngineFactory.create("chat")
    assert [row["provider_name"] for row in engine.describe()["models"]] == ["openai", "gateway"]
    assert engine.configs[1].timeout_seconds == 10
    reply = asyncio.run(engine.generate_response([llm.Message(role="user", content="hello")]))
    assert reply == "model reply" and calls == ["gpt-5.4", "vendor-model"]


def test_missing_keys_skip_only_unconfigured_provider_and_report_when_none_remain(profile_home, monkeypatch):
    write_profile(profile_home, MIXED)
    with pytest.raises(ValueError, match=r"OPENAI_API_KEY.*GATEWAY_API_KEY"):
        llm.EngineFactory.create("chat")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-primary-key")
    assert [config.provider_name for config in llm.EngineFactory.create().configs] == ["openai"]
    monkeypatch.delenv("OPENAI_API_KEY")
    monkeypatch.setenv("GATEWAY_API_KEY", "fake-backup-key")
    assert [config.provider_name for config in llm.EngineFactory.create().configs] == ["gateway"]


@pytest.mark.parametrize("description,old,new", [
    ("defined", 'provider = "gateway"', 'provider = "unknown"'),
    ("provider table", 'model = "vendor-model"', 'model = "vendor-model"\nbase_url = "https://elsewhere.example/v1"'),
    ("HTTPS", 'https://gateway.example/v1/', 'http://gateway.example/v1/'),
    ("HTTPS", 'https://gateway.example/v1/', 'https://user:private-key@gateway.example/v1/'),
    ("api_key_env", 'api_key_env = "GATEWAY_API_KEY"', 'api_key = "private-key"'),
    ("api_key_env", 'api_key_env = "GATEWAY_API_KEY"', 'api_key_env = "private-key"'),
    ("api_key_env", 'api_key_env = "GATEWAY_API_KEY"', ''),
    ("extra_body", 'extra_body = { choose = "route" }', 'extra_body = { model = "other" }'),
])
def test_named_provider_rejects_invalid_routes_without_disclosing_keys(description, old, new):
    with pytest.raises(ValueError, match=description) as error:
        model_routes(tomllib.loads(MIXED.replace(old, new)), "chat")
    assert "private-key" not in str(error.value)


def test_optional_loopback_auth_and_local_only_mind_route(profile_home):
    local = """
[providers.local]
protocol = "openai"
base_url = "http://127.0.0.1:8080/v1"

[engines.chat]
provider = "local"
model = "local-chat"

[engines.mind]
provider = "local"
model = "local-mind"
"""
    path = write_profile(profile_home, local)
    config, = llm.EngineFactory.create("chat").configs
    assert config.api_key == "" and "Authorization" not in config.chat_headers()
    assert load_route(path).model == "local-mind"
    path.write_text(local.replace("http://127.0.0.1:8080", "https://gateway.example")
                    .replace('protocol = "openai"', 'protocol = "openai"\napi_key_env = "GATEWAY_API_KEY"'))
    with pytest.raises(ValueError, match="loopback"):
        load_route(path, {"GATEWAY_API_KEY": "test-key"})


def test_native_gemini_uses_the_configured_endpoint_and_timeout(profile_home, monkeypatch):
    write_profile(profile_home, """
[providers.native]
protocol = "gemini"
base_url = "https://gemini-proxy.example"
api_key_env = "GATEWAY_API_KEY"

[engines.chat]
provider = "native"
model = "gemini-model-id"
timeout_seconds = 4
max_tokens = 256
""")
    monkeypatch.setenv("GATEWAY_API_KEY", "fake-gemini")
    sdk = MagicMock()
    aio = sdk.return_value.aio.__aenter__.return_value
    aio.models.generate_content = AsyncMock()
    response = aio.models.generate_content.return_value
    response.text, response.candidates, response.usage_metadata = "gemini reply", [], None
    monkeypatch.setattr(llm.genai, "Client", sdk)

    reply = asyncio.run(llm.EngineFactory.create().generate_response([llm.Message(role="user", content="hello")]))
    assert reply == "gemini reply"
    kwargs = sdk.call_args.kwargs
    assert kwargs["api_key"] == "fake-gemini"
    assert kwargs["http_options"].base_url == "https://gemini-proxy.example"
    assert kwargs["http_options"].timeout == 4000
    assert aio.models.generate_content.call_args.kwargs["config"].max_output_tokens == 256
