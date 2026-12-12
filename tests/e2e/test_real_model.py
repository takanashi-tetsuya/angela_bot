"""End-to-end turns against a real OpenAI-compatible server (llama.cpp, vLLM, ...).

Skipped unless ANGELA_E2E_BASE_URL is set, for example:

    ANGELA_E2E_BASE_URL=http://127.0.0.1:8080/v1 ANGELA_E2E_MODEL=local \\
    ANGELA_E2E_CONTEXT=131072 ANGELA_E2E_TOKENIZE_URL=http://127.0.0.1:8080/tokenize \\
    python -m pytest -m e2e tests/e2e

Memory is a stand-in, so no embedder is needed. These tests check behaviour a fake model cannot:
that the model ends every turn with respond, uses tools, and that compaction produces a summary.
"""
import os

import pytest

from angela.domain import Identity, Inbound
from angela.llm import LLM

from ..conftest import FakeMemory, RecordingChannel, make_config
from ..helpers import build_app

pytestmark = [pytest.mark.e2e,
              pytest.mark.skipif(not os.environ.get("ANGELA_E2E_BASE_URL"), reason="set ANGELA_E2E_BASE_URL")]

OWNER = Identity("telegram", "42")


def real_config(tmp_path, **extra):
    route = {"base_url": os.environ.get("ANGELA_E2E_BASE_URL", ""), "model": os.environ.get("ANGELA_E2E_MODEL", "local"),
             "context_window": int(os.environ.get("ANGELA_E2E_CONTEXT", "131072")), "timeout_seconds": 600}
    if os.environ.get("ANGELA_E2E_TOKENIZE_URL"):
        route["tokenize_url"] = os.environ["ANGELA_E2E_TOKENIZE_URL"]
    if os.environ.get("ANGELA_E2E_API_KEY"):
        route["api_key_env"] = "ANGELA_E2E_API_KEY"
    models = {"routes": {"main": route}, "tasks": {"chat": ["main"], "fast": ["main"]}}
    return make_config(tmp_path, models=models, **extra)


def real_app(config):
    return build_app(config, LLM(config.models), FakeMemory())  # type: ignore[arg-type]


async def say(app, text):
    channel = RecordingChannel()
    await app.assistant.handle(Inbound(OWNER, text), channel)
    return channel


async def test_a_turn_ends_with_one_reply(tmp_path):
    app = real_app(real_config(tmp_path))
    channel = await say(app, "こんにちは！今日はいい天気だね。")
    assert len(channel.sent) == 1 and channel.sent[0].strip()
    assert app.assistant.s.events.running("owner") == []


async def test_the_model_keeps_a_working_note_when_asked(tmp_path):
    app = real_app(real_config(tmp_path))
    channel = await say(app, "メモしておいて：来週の金曜日は歯医者。ノートに書いてね。")
    assert channel.sent
    notes = app.assistant.s.notes.active()
    assert notes and any("歯医者" in note.text or "dentist" in note.text.lower() for note in notes)


async def test_compaction_writes_a_real_summary(tmp_path):
    config = real_config(tmp_path, conversation={"keep_recent_messages": 4})
    app = real_app(config)
    history = app.assistant.s.history
    for index in range(40):
        history.append("user", f"京都旅行の計画 その{index}: 予算は{index}万円くらいかな", "telegram")
        history.append("assistant", f"了解、その{index}もメモしたよ", "telegram")
    assert await app.assistant.s.context.compact()
    summary = app.assistant.s.context.summary()
    assert summary and summary.text.strip() and "search_history" not in summary.text
