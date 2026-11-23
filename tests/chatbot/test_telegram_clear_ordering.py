import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from services.core.adapters import telegram as telegram
from services.core.chatbot.conversation import ConversationSessionBuffer


def update(text, update_id):
    message = SimpleNamespace(text=text, caption=None, photo=[], sticker=None, message_thread_id=None)
    return SimpleNamespace(
        update_id=update_id, message=message, effective_message=message,
        effective_chat=SimpleNamespace(type="private", id=782),
        effective_user=SimpleNamespace(id=782, username="tester"),
    )


@pytest.mark.parametrize("already_processing", [False, True])
def test_clear_acknowledges_after_prior_telegram_turn_is_committed(monkeypatch, already_processing):
    monkeypatch.delenv("TELEGRAM_TEST_INVITE", raising=False)
    monkeypatch.setenv("TELEGRAM_WHITELIST_ENABLED", "false")
    monkeypatch.setenv("BOT_DEBOUNCE_WAIT", "0")

    async def check():
        sessions = ConversationSessionBuffer()
        started, release = asyncio.Event(), asyncio.Event()
        order = []

        async def process_message(*, conversation_key, text, send_text, **kwargs):
            started.set()
            await release.wait()
            await send_text("previous reply")
            sessions.add(conversation_key, "user", text)
            order.append("committed")
            return True

        async def command_reply(identity, text, *, conversation_key):
            assert text == "/clear@fixture_bot"
            sessions.clear(conversation_key)
            order.append("cleared")
            return "已清空"

        async def send_message(*, text, **kwargs):
            order.append(text)

        runtime = SimpleNamespace(process_message=process_message, command_reply=command_reply,
                                  event_deduplicator=Mock())
        context = SimpleNamespace(application=SimpleNamespace(bot_data={"adapter_runtime": runtime}),
                                  bot=SimpleNamespace(id=709, send_message=send_message, send_chat_action=AsyncMock()))
        message = update("old context", 1401)
        scope = telegram.telegram_conversation_key(message, telegram.telegram_identity(message))
        sessions.add("other chat", "user", "keep")
        await telegram.handle_message(message, context)
        if already_processing:
            await started.wait()
        clear = asyncio.create_task(telegram.handle_command(update("/clear@fixture_bot", 1402), context))
        try:
            await asyncio.sleep(0)
            assert not order
        finally:
            release.set()
            await clear
        assert order == ["previous reply", "committed", "cleared", "已清空"]
        assert sessions.get(scope) == []
        assert [turn.content for turn in sessions.get("other chat")] == ["keep"]

    asyncio.run(asyncio.wait_for(check(), timeout=3))
