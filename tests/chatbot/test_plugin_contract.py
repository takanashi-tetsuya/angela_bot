"""Exercise the host-facing memory API with the real plugin and a substitute."""
import asyncio
from uuid import uuid4

import pytest

from services.core.plugin_manager import load_memory
from services.core.chatbot import settings
from packages.protocol.contracts import paths
from packages.protocol.contracts.identity import PlatformIdentity
from packages.protocol.contracts.memory import MemoryPlugin, MemoryRoute, RetrievedMemory


class InMemoryPlugin:
    backend_name = "fixture"
    supports_documents = False
    storage_identity = "local-fixture"

    def __init__(self, _home):
        self.receipts = set()

    async def initialize(self):
        pass

    async def close(self):
        pass

    def recorded_at(self):
        return "2026-01-01T12:00:00+00:00"

    async def recall(self, identity, question, route=None, **options):
        return RetrievedMemory("")

    async def stats(self, identity, *, session_id=None, knowledge_bases=None):
        return {self.backend_name: {"events": len(self.receipts)}}

    async def commit_delivered_exchange(self, identity, user_text, reply_text, *,
                                        delivery_id, session_id, recorded_at, clarification_of=None):
        self.receipts.add((identity.key, session_id, delivery_id))


@pytest.mark.parametrize("factory", [load_memory, InMemoryPlugin], ids=["associative", "substitute"])
def test_memory_plugin_delivery_contract(tmp_path, monkeypatch, factory):
    monkeypatch.setenv("SENNMEM_MEMORY_MODE", "baseline")
    monkeypatch.setenv("AEVNEMA_DIALOG_DIR", str(tmp_path / "dialog"))

    async def exercise(memory: MemoryPlugin):
        assert isinstance(memory, MemoryPlugin)
        await memory.initialize()
        try:
            identity = PlatformIdentity("console", "fixture")
            receipt = dict(session_id="room", delivery_id=uuid4().hex, recorded_at=memory.recorded_at())
            for _ in range(2):
                await memory.commit_delivered_exchange(identity, "我喜歡陶藝。", "我記住了。", **receipt)
            detail = await memory.stats(identity, session_id="room")
            assert detail[memory.backend_name]["events"] == 1
            response = await memory.recall(identity, "hi", MemoryRoute(False, False, False, "casual"),
                                           session_id="room")
            assert isinstance(response, RetrievedMemory)
        finally:
            await memory.close()

    asyncio.run(exercise(factory(tmp_path)))


def test_bundled_paths_and_home_overrides(tmp_path):
    profile = "config/openai_tiered.toml"
    bundled = settings.PACKAGE_ROOT / profile
    assert settings.resource_path(profile, home=tmp_path) == bundled
    assert settings.resource_path("chatbot/" + profile, home=tmp_path) == bundled
    assert settings.resource_path("core/chatbot/" + profile, home=tmp_path) == bundled
    assert settings.resource_path("services/core/chatbot/" + profile, home=tmp_path) == bundled
    custom = tmp_path / profile
    custom.parent.mkdir()
    custom.touch()
    assert settings.resource_path(profile, home=tmp_path) == custom


def test_environment_from_legacy_home_and_current_layout(tmp_path, monkeypatch):
    loaded = []
    monkeypatch.setattr(settings, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(settings, "load_dotenv", loaded.append)
    legacy = tmp_path / "chatbot" / ".env"
    legacy.parent.mkdir()
    legacy.touch()
    settings.load_environment()
    assert loaded == [legacy, tmp_path / ".env"]
    loaded.clear()
    intermediate = tmp_path / "core/chatbot" / ".env"
    intermediate.parent.mkdir(parents=True)
    intermediate.touch()
    settings.load_environment()
    assert loaded == [intermediate, tmp_path / ".env"]
    loaded.clear()
    current = tmp_path / "services/core/chatbot" / ".env"
    current.parent.mkdir(parents=True)
    current.touch()
    settings.load_environment()
    assert loaded == [current, tmp_path / ".env"]


def test_wheel_defaults_to_user_data_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "_PACKAGE_PARENT", tmp_path / "site-packages")
    monkeypatch.delenv("ANGELA_HOME", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "user-data"))
    assert paths.application_home() == tmp_path / "user-data" / "angela-chatbot"
    monkeypatch.setenv("ANGELA_HOME", str(tmp_path / "my-bot"))
    assert paths.application_home() == tmp_path / "my-bot"
