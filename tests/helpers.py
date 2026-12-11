from __future__ import annotations

from angela.app import App, build
from angela.config import Config

from .conftest import FakeLLM, FakeMemory


def build_app(config: Config, llm: FakeLLM, memory: FakeMemory | None = None) -> App:
    return build(config, memory=memory or FakeMemory(), llm=llm)  # type: ignore[arg-type]
