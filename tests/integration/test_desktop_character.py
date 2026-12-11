"""The desktop character has its own published story and the existing local dialog scope."""
import asyncio
from concurrent.futures import ThreadPoolExecutor

from packages.plugins.memory.character_library import character_memory, install_character_library
from packages.plugins.memory.src.sennmem.dialog_encoding import encode_turn
from packages.plugins.memory.src.sennmem.store import MemoryStore
from packages.protocol.contracts.identity import PlatformIdentity
from services.core.adapters.desktop import DesktopChat, desktop_profile
from services.core.chatbot.persona import get_persona_names, get_speaking_persona_prompt
from services.core.chatbot.settings import resource_path
from services.core.chatbot.web_terms import classify_chat_turn
from services.core.event_bus import EventBus
from services.core.state_manager import StateManager


def test_canon_install_and_sources(tmp_path):
    profile = resource_path("prompts/angela_2014.toml")
    with ThreadPoolExecutor(max_workers=4) as pool:
        paths = list(pool.map(lambda _: install_character_library(profile, tmp_path), range(4)))
    assert len(set(paths)) == 1
    with MemoryStore(paths[0]) as store:
        assert len(store.episodes()) == 6
        assert len(store.index_nodes()) == len(store.hardlinks()) == 22
        assert len(store.concepts()) == len(store.exploration_edges()) == 4
        assert len(store.associations()) == 11
        assert all(ep.source.startswith("https://") and ep.source_text for ep in store.episodes())
        assert "ディンゴ" in store.get_episode("angela2014:partnership").summary


def test_desktop_turn_scopes_its_persona():
    previous = get_persona_names()
    async def exercise():
        observed = []
        class Runtime:
            async def handle_message(self, message, delivery):
                observed.append((get_persona_names(), get_speaking_persona_prompt(), message.session_key))
                assert message.voice_turn
                assert delivery.on_presentation is not None
                await delivery.send_text("応答します。")
                return True
            async def close(self):
                pass
        async def factory():
            return Runtime()
        desktop, bus = DesktopChat(factory), EventBus()
        try:
            await desktop.handle("こんにちは", bus, StateManager(bus), voice_turn=True)
        finally:
            await desktop.close()
        names, prompt, session = observed[0]
        assert "アンジェラ・バルザック" in names and "natural Japanese" in prompt and "阿洛娜" not in prompt
        assert "ディーヴァ" in prompt and "丁戈" not in prompt
        assert session == "desktop:local:session:default"
        assert get_persona_names() == previous
    asyncio.run(exercise())


def test_desktop_reopens_personal_memory_with_canon_isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("SENNMEM_MEMORY_MODE", "baseline")
    monkeypatch.setenv("AEVNEMA_DIALOG_DIR", str(tmp_path / "data/desktop/dialog"))
    who = PlatformIdentity("desktop", "local")
    other = PlatformIdentity("desktop", "different")
    session = who.key + ":session:default"
    async def exercise():
        first = character_memory(tmp_path, resource_path("prompts/angela_2014.toml"))
        await first.initialize()
        try:
            await first.commit_delivered_exchange(who, "私のことはアオと呼んでください。", "わかったわ。", session_id=session,
                delivery_id="b0b42beb-aab6-45e0-a370-f4506560a04a", recorded_at="2026-11-23T08:00:00+09:00")
        finally:
            await first.close()
        second = character_memory(tmp_path, resource_path("prompts/angela_2014.toml"))
        await second.initialize()
        try:
            assert any("アオ" in text for _, text in second.recent_sources(who, session))
            assert not second.recent_sources(other, other.key + ":session:default")
            assert second.authorize_knowledge_bases(who, None) == ("angela-2014",)
            assert second.authorize_knowledge_bases(other, None) == ()
        finally:
            await second.close()
    asyncio.run(exercise())


def test_japanese_address_requires_the_callers_direct_instruction():
    def claims(text):
        return encode_turn(source_id="source", role="user", speaker="local", text=text,
                           recorded_at="2026-11-23T08:00:00+09:00")[1]

    positive, = claims("私のことは「アオ」と呼んでください。")
    withdrawal, = claims("私をアオと呼ばないでね。")
    assert (positive.kind, positive.value) == ("preference", "アオ")
    assert (withdrawal.kind, withdrawal.value) == ("retract", "アオ")
    route = asyncio.run(classify_chat_turn("私を「アオ」と呼んでね。", None))
    assert route.memory_scope == "private" and not route.terms
    for phrase in ("友人は「私をアオと呼んで」と言った。", "もしよければ,私をアオと呼んでください。",
                   "今回だけ,私をアオと呼んでね。", "彼をアオと呼んで。"):
        assert not claims(phrase)
