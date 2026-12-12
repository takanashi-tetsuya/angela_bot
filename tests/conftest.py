from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from angela.config import Config
from angela.domain import Reply
from angela.llm import Completion, LLMError, ToolCall
from angela.llm.tokens import estimate_messages
from angela.memory import MemoryItem

ROOT = Path(__file__).resolve().parents[1]


def make_config(tmp_path: Path, **overrides: Any) -> Config:
    data: dict[str, Any] = {
        "owner": {"name": "", "ids": {"telegram": ["42"], "qq": ["c2c:owner"]}},
        "models": {"routes": {"main": {"base_url": "http://model.invalid/v1", "model": "test"}},
                   "tasks": {"chat": ["main"]}},
        "memory": {"embedder": {"base_url": "http://model.invalid/v1", "model": "embed", "dims": 8}},
        "conversation": {"debounce_seconds": 0},
    }
    # Recall planning adds a fast-model call per turn; tests that need it turn it on.
    data["memory"]["plan_recall"] = False
    for key, value in overrides.items():
        data[key] = {**data.get(key, {}), **value} if isinstance(value, dict) else value
    return Config(home=tmp_path, **data)


def respond(text: str, emotion: str = "happy", action: str | None = None) -> Completion:
    arguments = {"text": text, "emotion": emotion, **({"action": action} if action else {})}
    return call("respond", **arguments)


def call(name: str, **arguments: Any) -> Completion:
    raw = json.dumps(arguments)
    return Completion("", [ToolCall(f"call_{name}", name, arguments, raw)])


class FakeLLM:
    """Plays back scripted completions; dicts answer complete_json."""

    def __init__(self, *script: Any) -> None:
        self.script = list(script)
        self.requests: list[dict[str, Any]] = []

    window = 32768

    def supports_vision(self, task: str = "chat") -> bool:
        return False

    def context_window(self, task: str = "chat") -> int:
        return self.window

    def reply_reserve(self, task: str = "chat", max_tokens: int | None = None) -> int:
        return min(max_tokens or 4096, self.window // 4)

    def input_budget(self, task: str = "chat", max_tokens: int | None = None) -> int:
        return self.window - self.reply_reserve(task, max_tokens)

    async def count_tokens(self, task, messages, tools=None) -> int:
        return estimate_messages(messages, tools)

    def _next(self) -> Any:
        if not self.script:
            raise LLMError("script exhausted")
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def complete(self, task, messages, *, tools=None, json_schema=None, max_tokens=None, temperature=None):
        # Recorded as the real client sends it: keys starting with "_" are Angela's own bookkeeping.
        sent = [{k: v for k, v in m.items() if not k.startswith("_")} for m in messages]
        self.requests.append({"task": task, "messages": sent, "tools": tools})
        item = self._next()
        return item if isinstance(item, Completion) else Completion(json.dumps(item))

    async def complete_json(self, task, messages, schema, *, max_tokens=None):
        self.requests.append({"task": task, "messages": messages, "schema": schema})
        item = self._next()
        if not isinstance(item, dict):
            raise LLMError("expected JSON")
        return item

    async def close(self) -> None:
        return None


class FakeMemory:
    async def close(self) -> None:
        pass

    def __init__(self) -> None:
        self.items: list[MemoryItem] = []
        self.ingested: list[list[dict[str, str]]] = []
        self.metadata: list[dict | None] = []

    async def search(self, query: str, limit: int) -> list[MemoryItem]:
        return [item for item in self.items if any(word in item.text for word in query.split())][:limit]

    async def list(self, limit: int = 100) -> list[MemoryItem]:
        return self.items[:limit]

    async def ingest(self, messages: list[dict[str, str]], metadata=None) -> None:
        self.ingested.append(messages)
        self.metadata.append(metadata)

    async def remember(self, fact: str, metadata=None) -> None:
        self.items.append(MemoryItem(f"m{len(self.items) + 1:08d}", fact))
        self.metadata.append(metadata)

    async def forget(self, memory_id: str) -> bool:
        before = len(self.items)
        self.items = [item for item in self.items if item.id != memory_id]
        return len(self.items) < before


class RecordingChannel:
    def __init__(self, platform: str = "telegram") -> None:
        self.platform = platform
        self.sent: list[str] = []
        self.presented: list[Reply] = []
        self.typing_states: list[bool] = []

    async def send(self, text: str) -> None:
        self.sent.append(text)

    async def typing(self, active: bool) -> None:
        self.typing_states.append(active)

    async def present(self, reply: Reply) -> None:
        self.presented.append(reply)


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return make_config(tmp_path)


@pytest.fixture
def memory() -> FakeMemory:
    return FakeMemory()
