import asyncio
import base64
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from services.core.chatbot.llm import codex_cli
from services.core.chatbot.llm.engine import EngineFactory, LLMEngine, LLMConfig, Message
from services.core.chatbot.llm.progress_stream import ProgressStreamingEngine, ProgressStreamTimeout
from services.core.chatbot.conversation import ConversationSessionBuffer

MODEL = "gpt-6.2-sol"
VERDICT = {"type": "json_schema", "json_schema": {
    "name": "gate", "strict": True, "schema": {
        "type": "object", "properties": {"decision": {"enum": ["allow", "block"]}},
        "required": ["decision"], "additionalProperties": False}}}

# Use a real offline executable to check subprocess input, metadata and cleanup.
FAKE = r'''#!/usr/bin/env python3
import json, os, pathlib, sys, time
args = sys.argv[1:]
def arg(key): return args[args.index(key)+1]
def emit(event): print(json.dumps(event), flush=True)
source = json.loads(sys.stdin.read().split("\n", 1)[1])
mode = source["messages"][-1]["content"]
config = dict(v.split("=",1) for k,v in zip(args,args[1:]) if k=="--config")
assert json.loads(config["model_provider"]) == "openai"
assert json.loads(config["forced_login_method"]) == "chatgpt"
assert json.loads(config["model_reasoning_effort"]) == "low"
assert config["features.shell_tool"] == "false"
assert all(x in args for x in ["--ignore-user-config","--ignore-rules","--no-daemon","--ephemeral","--json"])
assert arg("--sandbox") == "read-only" and arg("--model") == "gpt-6.2-sol"
assert not any(k in os.environ for k in ["OPENAI_BASE_URL","OPENAI_API_KEY","OPENROUTER_API_KEY","QQ_CLIENT_SECRET"])
catalog = json.loads(pathlib.Path(json.loads(config["model_catalog_json"])).read_text())["models"]
assert [m["slug"] for m in catalog] == ["gpt-6.2-sol"]
if isinstance(mode,list):
    assert mode[1] == {"type":"supplied_image","ordinal":1}
    assert pathlib.Path(arg("--image")).read_bytes() == b"supplied image"
    mode = "image"
root = pathlib.Path(os.environ["CODEX_HOME"])
(root/"pid").write_text(str(os.getpid()))
(root/"cwd").write_text(os.getcwd())
(root/"input").write_text(json.dumps(source))
if mode == "before-events": time.sleep(5)
emit({"type":"thread.started","thread_id":"test"})
emit({"type":"item.completed","item":{"type":"error","message":"Code Mode is unavailable because code-mode host is disabled."}})
emit({"type":"turn.started"})
if mode == "sleep": time.sleep(5)
if mode == "tool": emit({"type":"item.started","item":{"type":"command_execution"}})
if mode == "model": emit({"type":"item.started","model":"wrong","item":{"type":"agent_message"}})
if mode == "provider-error": emit({"type":"turn.failed","message":"private provider details"})
if mode == "stall":
    emit({"type":"item.completed","item":{"type":"reasoning","text":"actual reasoning"}})
    time.sleep(5)
if mode in ("strict","bad-schema"):
    assert "decision" in json.loads(pathlib.Path(arg("--output-schema")).read_text())["properties"]
    out = json.dumps({"decision":"unexpected" if mode=="bad-schema" else "allow"})
else:
    out = json.dumps({"text":'{"ok":true}' if mode=="object" else "answer"})
emit({"type":"item.completed","item":{"type":"agent_message","text":out}})
pathlib.Path(arg("--output-last-message")).write_text(json.dumps({"text":"wrong"}) if mode=="mismatch" else out)
if mode != "partial": emit({"type":"turn.completed","usage":{"output_tokens":9}})
if mode == "exit": sys.exit(1)
'''


@pytest.fixture
def fixture_cli(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    for key in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "QQ_CLIENT_SECRET", "OPENROUTER_API_KEY"):
        monkeypatch.setenv(key, "test-only")
    (tmp_path / "models_cache.json").write_text(json.dumps({"models": [
        {"slug": "other"}, {"slug": MODEL, "supported_reasoning_levels": [{"effort": "low"}]}]}))
    exe = tmp_path / "codex"
    exe.write_text(FAKE)
    exe.chmod(0o700)
    return str(exe)


def call(exe, mode, **kwargs):
    return asyncio.run(codex_cli.generate(messages=[{"role": "user", "content": mode}],
                                          codex_path=exe, **kwargs))


@pytest.mark.parametrize(("mode", "fmt", "answer"), [
    ("text", None, "answer"), ("strict", VERDICT, '{"decision": "allow"}'),
    ("object", {"type": "json_object"}, '{"ok":true}'),
])
def test_real_process_validated_text_and_cleanup(fixture_cli, tmp_path, mode, fmt, answer):
    result = call(fixture_cli, mode, response_format=fmt, system_prompt="persona")
    assert result.text == answer and result.model == MODEL and result.observed_model is None
    assert result.usage == {"output_tokens": 9}
    assert json.loads((tmp_path / "input").read_text()) == {
        "instructions": "persona", "messages": [{"role": "user", "content": mode}]}
    assert not Path((tmp_path / "cwd").read_text()).parent.exists()


@pytest.mark.parametrize("mode", ["tool", "model", "provider-error", "mismatch", "bad-schema", "exit", "partial"])
def test_rejects_protocol_and_output_failures(fixture_cli, mode):
    with pytest.raises(codex_cli.CodexError) as observed:
        call(fixture_cli, mode, response_format=VERDICT if mode == "bad-schema" else None)
    assert "private provider" not in str(observed.value)


def test_local_image_is_attached_only_from_supplied_bytes(fixture_cli):
    parts = [{"type": "text", "text": "describe"}, {"type": "image_url", "image_url": {
        "url": "data:image/png;base64," + base64.b64encode(b"supplied image").decode()}}]
    assert call(fixture_cli, parts).text == "answer"
    parts[-1]["image_url"]["url"] = "file:///unrelated/input"
    with pytest.raises(ValueError, match="inline"):
        call(fixture_cli, parts)


def test_progress_and_deadlines(fixture_cli, tmp_path):
    seen = []
    cfg = LLMConfig(provider="codex_cli", model_name=MODEL, codex_path=fixture_cli)
    wire = ProgressStreamingEngine(cfg, first_output_timeout=.45, idle_timeout=.15,
                                  observer=lambda name, data: seen.append(name))
    result = asyncio.run(wire.generate_response([Message(role="user", content="strict")],
                                                request_options={"response_format": VERDICT}))
    assert json.loads(result) == {"decision": "allow"}
    assert seen == ["begin", "progress", "end"] and result.finish_reason == "stop"
    assert result.response_model is None
    for mode, expected in [("sleep", "first_output_timeout"), ("stall", "idle_timeout")]:
        with pytest.raises(ProgressStreamTimeout) as exc:
            asyncio.run(wire.generate_response([Message(role="user", content=mode)]))
        assert exc.value.kind == expected
        with pytest.raises(ProcessLookupError):
            os.kill(int((tmp_path / "pid").read_text()), 0)


@pytest.mark.parametrize(("mode", "marker"), [
    ("before-events", "process_started"), ("sleep", "turn.started"), ("stall", "reasoning.completed"),
])
def test_total_deadline_reports_verified_marker_and_reaps(fixture_cli, tmp_path, mode, marker):
    with pytest.raises(codex_cli.CodexTimeout) as failure:
        call(fixture_cli, mode, timeout_seconds=.5, system_prompt="secret prompt")
    error = failure.value
    assert isinstance(error, TimeoutError)
    assert error.limit_seconds == .5 and error.elapsed_seconds >= .5 and error.last_event == marker
    assert str(error) == (f"Codex local deadline expired after {error.elapsed_seconds:.2f}s "
                          f"(limit=0.5s, last_event={marker})")
    assert not Path((tmp_path / "cwd").read_text()).parent.exists()
    with pytest.raises(ProcessLookupError):
        os.kill(int((tmp_path / "pid").read_text()), 0)


def test_callback_timeout_is_not_reported_as_subprocess_deadline(fixture_cli):
    async def listener(_kind, _text):
        raise TimeoutError("observer deadline")
    with pytest.raises(TimeoutError, match="observer deadline") as failure:
        call(fixture_cli, "stall", timeout_seconds=5, progress=listener)
    assert not isinstance(failure.value, codex_cli.CodexTimeout)


@pytest.mark.parametrize("attempts,total_limit", [(1, None), (2, .5)])
def test_exhausted_codex_engine_preserves_its_local_deadline(fixture_cli, attempts, total_limit):
    config = LLMConfig(provider="codex_cli", model_name=MODEL, codex_path=fixture_cli, timeout_seconds=.5)
    engine = LLMEngine([config], max_retries=attempts, retry_delay=0)
    with pytest.raises(codex_cli.CodexTimeout) as observed:
        asyncio.run(engine.generate_response([Message(role="user", content="sleep")], deadline_seconds=total_limit))
    assert observed.value.last_event == "turn.started" and 0 < observed.value.limit_seconds <= .5


def test_codex_engine_preserves_ordinary_provider_failure(fixture_cli):
    config = LLMConfig(provider="codex_cli", model_name=MODEL, codex_path=fixture_cli)
    engine = LLMEngine([config], max_retries=1)
    with pytest.raises(RuntimeError, match="CodexError") as observed:
        asyncio.run(engine.generate_response([Message(role="user", content="provider-error")]))
    assert "private provider" not in str(observed.value)


def test_external_cancellation_reaps_process_and_private_files(fixture_cli, tmp_path):
    async def run():
        task = asyncio.create_task(codex_cli.generate(messages=[{"role": "user", "content": "sleep"}],
                                                      codex_path=fixture_cli))
        async with asyncio.timeout(2):
            while not (tmp_path / "pid").exists():
                await asyncio.sleep(.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(run())
    with pytest.raises(ProcessLookupError):
        os.kill(int((tmp_path / "pid").read_text()), 0)
    assert not Path((tmp_path / "cwd").read_text()).parent.exists()


def test_factory_preflight_and_shared_writer(fixture_cli, tmp_path, monkeypatch):
    model_config = tmp_path / "bot.toml"
    model_config.write_text(
        f'[defaults]\nprovider="codex_cli"\nmodel="{MODEL}"\nreasoning_effort="low"\n'
        f'codex_path={json.dumps(fixture_cli)}\napi_key_env="IGNORED"\n'
        'base_url="https://unused.invalid"\n[[engines.chat]]\n')
    monkeypatch.setenv("MODEL_CONFIG_PATH", str(model_config))
    with patch("services.core.chatbot.llm.credentials.referenced_api_key", side_effect=AssertionError):
        engine = EngineFactory.create("chat")
    config = engine.configs[0]
    assert config.api_key == "" and config.base_url is None
    assert engine.describe()["models"][0]["reasoning_effort"] == "low"
    result = asyncio.run(engine.generate_response([Message(role="user", content="text")]))
    assert result == "answer" and result.usage == {"output_tokens": 9}
    with pytest.raises(ValueError, match="without fallbacks"):
        LLMEngine([config, LLMConfig(provider="openai", model_name="remote", api_key="fixture")])
    with pytest.raises(ValueError, match="reasoning effort"):
        codex_cli.preflight(codex_path=fixture_cli, reasoning_effort="high")


@pytest.mark.parametrize("streaming", [False, True])
def test_writer_can_forward_chat_session_turns_without_internal_source_fields(fixture_cli, tmp_path, streaming):
    sessions = ConversationSessionBuffer()
    sessions.add("room", "user", "previous turn", message_id="first", source_user_text="private metadata")
    sessions.add("room", "assistant", "previous answer", message_id="second")
    messages = sessions.get("room") + [Message(role="user", content="text")]
    config = LLMConfig(provider="codex_cli", model_name=MODEL, codex_path=fixture_cli)
    engine = ProgressStreamingEngine(config) if streaming else LLMEngine([config])
    reply = asyncio.run(engine.generate_response(messages, system_prompt="persona"))
    assert reply == "answer" and reply.finish_reason == "stop"
    assert json.loads((tmp_path / "input").read_text()) == {
        "instructions": "persona",
        "messages": [{"role": "user", "content": "previous turn"},
                     {"role": "assistant", "content": "previous answer"},
                     {"role": "user", "content": "text"}],
    }
