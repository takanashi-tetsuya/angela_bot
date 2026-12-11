"""Offline acceptance of desktop + Telegram using the real shared runtime."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from packages.plugins.memory.mem0_backend import Mem0Backend
from packages.protocol.contracts.personal_owner import PersonalOwner, DESKTOP_SESSION
from packages.protocol.contracts.identity import PlatformIdentity
from services.core.adapters.desktop import DesktopChat
from services.core.adapters import telegram
from services.core.chatbot.chat_service import ConversationCoordinator
from services.core.chatbot.conversation import ConversationSessionBuffer
from services.core.chatbot.delivery import DeliveryLedger
from services.core.chatbot.event_dedup import PersistentEventDeduplicator
from services.core.chatbot.llm.engine import GenerationText
from services.core.chatbot.recent_context import RecentContextStore
from services.core.chatbot.runtime import AdapterRuntime
from services.core.chatbot.telegram_life import SharedPersonalLife
from services.core.event_bus import EventBus
from services.core.state_manager import StateManager


@pytest.mark.parametrize('remote_kind', ['clear', 'dialogue'])
def test_real_owner_surfaces_share_turn_order_and_working_context(tmp_path, monkeypatch, remote_kind):
    owner = PersonalOwner("782")
    identity = PlatformIdentity("desktop", "local")
    request = "整数論を勉強しています。"
    answer = "面白そうね。"
    monkeypatch.setenv("ANGELA_TELEGRAM_MIND_USER_ID", owner.telegram_id)
    monkeypatch.setenv("TELEGRAM_WHITELIST_ENABLED", "true")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", owner.telegram_id)
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHATS", "")
    monkeypatch.delenv("TELEGRAM_TEST_INVITE", raising=False)
    monkeypatch.setenv("MEM0_DIR", str(tmp_path / "memory"))

    async def run():
        from services.mind.runtime import MindRuntime
        from unittest.mock import patch
        mind = MindRuntime(tmp_path / "mind")
        with patch("services.mind.runtime.role_background", return_value=("sample", "アンジェラ")):
            assert await mind.start(background=False)
        memory = Mem0Backend(tmp_path / "memory", embedding="lexical")
        memory.personal_owner = owner
        await memory.initialize()
        monkeypatch.setattr(memory, "recorded_at", lambda: "2026-12-10T21:15:00+09:00")
        life = SharedPersonalLife(mind, owner)
        started, release = asyncio.Event(), asyncio.Event()
        writer_inputs = []
        async def respond(**kwargs):
            writer_inputs.append([(row.role, row.content) for row in kwargs["messages"]])
            started.set()
            await release.wait()
            return GenerationText(answer, finish_reason="stop")
        sessions = ConversationSessionBuffer(recent_store=RecentContextStore(tmp_path / "recent.sqlite", archive=True),
                                             personal_owner=owner)
        model = SimpleNamespace(generate_response=AsyncMock(side_effect=respond))
        coordinator = ConversationCoordinator(chat_engine=model, memory_system=memory,
            system_prompt_factory=lambda _: "system", sessions=sessions)
        runtime = AdapterRuntime(memory=memory, journal=None, model_settings_store=None,
            coordinator=coordinator, vision_engine=None, semaphore=asyncio.Semaphore(1),
            event_deduplicator=PersistentEventDeduplicator(tmp_path / "events.sqlite"),
            delivery_ledger=DeliveryLedger(tmp_path / "delivery.sqlite"), character_life=life)
        desktop = DesktopChat(runtime_factory=AsyncMock(return_value=runtime))
        desktop._life = life
        bus = EventBus()
        order = []
        async def collect(event):
            if event["type"] == "chat.reply":
                order.append(("desktop", event["payload"]["text"]))
        bus.subscribe(collect)
        async def remote_send(**kwargs):
            order.append(("telegram", kwargs["text"]))
        context = SimpleNamespace(application=SimpleNamespace(bot_data={"adapter_runtime": runtime}),
            bot=SimpleNamespace(id=709, username="fixture_bot", send_message=remote_send,
                                send_chat_action=AsyncMock()))
        msg = SimpleNamespace(text="/clear", caption=None, photo=[], sticker=None, message_thread_id=None)
        update = SimpleNamespace(update_id=1402, message=msg, effective_message=msg,
            effective_chat=SimpleNamespace(type="private", id=782),
            effective_user=SimpleNamespace(id=782, username="tester"))
        try:
            local = asyncio.create_task(desktop.handle(request, bus, StateManager(bus)))
            await asyncio.wait_for(started.wait(), 3)
            if remote_kind == "clear":
                remote = asyncio.create_task(telegram.handle_command(update, context))
            else:
                remote = asyncio.create_task(telegram._process_merged_message(
                    chat_id=782, identity=PlatformIdentity("telegram", owner.telegram_id),
                    user_text="さっきの続き", images=[], conversation_key=owner.telegram_session,
                    context=context))
            # Wait until both admitted turns exist: remote must be blocked on the shared lock.
            for _ in range(100):
                if runtime.session_state.snapshot()[1] == 2:
                    break
                await asyncio.sleep(.001)
            assert runtime.session_state.snapshot()[1] == 2
            assert not remote.done() and not order
            release.set()
            await asyncio.wait_for(asyncio.gather(local, remote), 5)
            assert order[0] == ("desktop", answer)
            assert order[1][0] == "telegram"
            local_context = sessions.get_for(identity, DESKTOP_SESSION)
            remote_context = sessions.get_for(PlatformIdentity("telegram", owner.telegram_id), owner.telegram_session)
            assert local_context == remote_context
            if remote_kind == "clear":
                assert "已清空" in order[1][1]
                assert not local_context
                assert model.generate_response.await_count == 1
            else:
                assert order[1][1] == answer
                assert model.generate_response.await_count == 2
                stamp = "2026-12-10T12:15:00+00:00"
                assert writer_inputs[0][-1] == ("user", f"[Message recorded at: {stamp}]\n{request}")
                assert ("user", f"[History recorded at: {stamp}]\n{request}") in writer_inputs[-1]
                assert any(role == "assistant" and text.startswith("[History recorded at: ")
                           and text.endswith("\n" + answer) for role, text in writer_inputs[-1])
                assert [row.content for row in local_context] == [request, answer, "さっきの続き", answer]
            # Raw clear notices never become an exchange.
            entries = runtime.delivery_ledger.pending_commits()
            assert not entries
            events, count = runtime.session_state.snapshot()
            assert count == 0
            assert sum(e.phase == "reply_ready" for e in events) == (1 if remote_kind == "clear" else 2)
            assert sum(e.phase == "transport_ack" for e in events) == 2
        finally:
            release.set()
            await desktop.close()
            await mind.close()

    asyncio.run(run())
