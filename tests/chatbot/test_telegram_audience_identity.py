"""A Telegram group's admission mode must not grant access to a private identity."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.core.adapters import telegram as tg
from services.core.chatbot.group_floor import GroupFloor
from services.core.chatbot.initiative import GroupAttention
from tests.psychology.test_role_state_integration import PERSONA, make_runtime


def update(chat, kind, user, topic, text, event_id):
    message = SimpleNamespace(text=text, caption=None, photo=None, sticker=None,
                              reply_to_message=None, message_thread_id=topic)
    return SimpleNamespace(effective_chat=SimpleNamespace(id=chat, type=kind),
                           effective_user=SimpleNamespace(id=user, username="fixture",
                                                          full_name="Fixture", is_bot=False),
                           message=message, effective_message=message, update_id=event_id)


@pytest.mark.parametrize("mode", ["mentions", "all", "attention"])
def test_private_state_never_reaches_group_messages_or_commands(mode, tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_GROUP_MODE", mode)
    monkeypatch.setenv("TELEGRAM_WHITELIST_ENABLED", "true")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "71")
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHATS", "")
    monkeypatch.setenv("TELEGRAM_TEST_INVITE", "")
    monkeypatch.setenv("BOT_DEBOUNCE_WAIT", "0")

    async def on_loop(fn, /, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", on_loop)

    async def run():
        runtime, planner, writer, store, _ = make_runtime(tmp_path)
        bot = SimpleNamespace(id=99, username="arona_bot", send_message=AsyncMock(),
                              send_chat_action=AsyncMock())
        state = {"adapter_runtime": runtime}
        if mode == "attention":
            state.update(group_floor=GroupFloor(), group_attention=GroupAttention(), attention_pending=set())
        context = SimpleNamespace(bot=bot, application=SimpleNamespace(bot_data=state))

        async def chat(incoming):
            await tg.handle_message(incoming, context)
            key = tg.telegram_conversation_key(incoming, tg.telegram_identity(incoming))
            await tg.user_debounce_tasks[key]

        try:
            raw_private = "Synthetic personal note never shared with the group"
            private = update(71, "private", 71, None, raw_private, 1)
            await chat(private)
            assert tg.telegram_identity(private).key == "telegram:71"
            assert store.read(tg.telegram_identity(private), PERSONA).last_user_text == raw_private

            group = update(-100, "supergroup", 71, 5, "@arona_bot group question", 2)
            await chat(group)
            assert planner.calls[-1]["previous_role_state"] is None
            assert raw_private not in writer.calls[-1]["system_prompt"]
            assert tg.telegram_identity(group).key == "telegram:group:-100:5:71"
            assert store.read(tg.telegram_identity(group), PERSONA).last_user_text == group.message.text
            assert store.read(tg.telegram_identity(private), PERSONA).last_user_text == raw_private

            command = update(-100, "supergroup", 71, 5, "/identity", 3)
            await tg.handle_command(command, context)
            assert "ID：group:-100:5:71\n" in bot.send_message.await_args.kwargs["text"]
            assert bot.send_message.await_args.kwargs["message_thread_id"] == 5
            await tg.handle_command(update(-100, "supergroup", 71, 5, "/clear", 4), context)
            assert not runtime.coordinator.sessions.get(tg.telegram_conversation_key(group, tg.telegram_identity(group)))
            assert runtime.coordinator.sessions.get(tg.telegram_conversation_key(private, tg.telegram_identity(private)))

            denied = update(-100, "supergroup", 72, 5, "@arona_bot hello", 5)
            previous = bot.send_message.await_count
            await tg.handle_message(denied, context)
            await tg.handle_command(update(-100, "supergroup", 72, 5, "/identity", 6), context)
            assert not tg.user_debounce_tasks
            assert bot.send_message.await_count == previous
        finally:
            await runtime.close()

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["disabled", "mentions", "all", "attention"])
def test_all_group_policies_use_existing_attention_keys(mode, monkeypatch):
    monkeypatch.setenv("TELEGRAM_GROUP_MODE", mode)
    for chat, kind, user, topic, expected in (
        (-42, "group", 71, None, "group:-42:root:71"),
        (-42, "supergroup", 71, 5, "group:-42:5:71"),
        (-42, "supergroup", 71, 6, "group:-42:6:71"),
        (-43, "supergroup", 71, 5, "group:-43:5:71"),
        (-42, "supergroup", 72, 5, "group:-42:5:72"),
        (71, "private", 71, 5, "71"),
    ):
        assert tg.telegram_identity(update(chat, kind, user, topic, "test", 1)).platform_user_id == expected
