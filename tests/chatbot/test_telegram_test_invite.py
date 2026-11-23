import asyncio
from concurrent.futures import ThreadPoolExecutor
from logging import LogRecord
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from services.core.adapters import telegram as telegram
from services.core.chatbot.chat_service import ConversationCoordinator
from services.core.chatbot.runtime import AdapterRuntime
from services.core.chatbot.conversation import ConversationSessionBuffer


@pytest.fixture
def invite(tmp_path, monkeypatch):
    value = "fixture_owner_invite"
    path = tmp_path / "owner"
    monkeypatch.setenv("TELEGRAM_TEST_INVITE", value)
    monkeypatch.setenv("TELEGRAM_TEST_OWNER_FILE", str(path))
    monkeypatch.setenv("TELEGRAM_WHITELIST_ENABLED", "false")
    return value, path


def update(user, text, chat_type="private"):
    message = SimpleNamespace(text=text, caption="", message_thread_id=None)
    return SimpleNamespace(effective_user=SimpleNamespace(id=user, username="test", is_bot=False),
                           effective_chat=SimpleNamespace(id=user, type=chat_type), effective_message=message,
                           message=message, update_id=123)


def test_first_private_start_claims_owner_and_never_discloses_payload(invite):
    value, path = invite
    runtime = SimpleNamespace(event_deduplicator=Mock(), command_reply=AsyncMock(return_value="Ready"))
    context = SimpleNamespace(application=SimpleNamespace(bot_data={"adapter_runtime": runtime}),
                              bot=SimpleNamespace(id=10, send_message=AsyncMock()))
    for request in (update(1, "/start"), update(1, "/start wrong"), update(1, "/start 測試"),
                    update(1, "/start " + value, "supergroup"), update(1, "/tei question")):
        asyncio.run(telegram.handle_command(request, context))
    assert not path.exists()
    runtime.command_reply.assert_not_called()
    asyncio.run(telegram.handle_command(update(2, "/start " + value), context))
    assert path.read_text().strip() == "2"
    assert path.stat().st_mode & 0o777 == 0o600
    assert runtime.command_reply.call_args.args[1] == "/start"
    assert value not in str(runtime.event_deduplicator.mock_calls)
    assert telegram._telegram_allowed(update(2, "normal"))
    for request in (update(1, "hello"), update(1, "/start " + value), update(2, "/tei item", "group")):
        assert not telegram._telegram_allowed(request, claim_invite=True)


def test_whitelist_still_applies_and_simultaneous_claims_have_one_winner(invite, monkeypatch):
    value, path = invite
    monkeypatch.setenv("TELEGRAM_WHITELIST_ENABLED", "true")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "4,5")
    monkeypatch.delenv("TELEGRAM_ALLOWED_CHATS", raising=False)
    assert not telegram._telegram_allowed(update(3, "/start " + value), claim_invite=True)

    def claim(uid):
        return uid, telegram._telegram_allowed(update(uid, "/start " + value), claim_invite=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(claim, [4, 5]))
    assert [str(uid) for uid, won in claims if won] == [path.read_text().strip()]
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "3")
    assert not telegram._telegram_allowed(update(int(path.read_text()), "hello"))


def test_invite_is_excluded_from_ptb_log_and_ordinary_message(invite):
    value, path = invite
    assert telegram._telegram_allowed(update(2, "/start " + value), claim_invite=True)
    record = LogRecord("telegram.ext.Application", 10, __file__, 1, "update %s", ("/start " + value,), None)
    assert not telegram._omit_invite_from_log(record)
    asyncio.run(telegram.handle_message(update(2, "https://t.me/example?start=" + value), None))
    assert not telegram.user_message_buffers


@pytest.mark.parametrize("enrolled", [False, True])
def test_private_clear_confirms_actual_count_in_same_topic_and_keeps_access_scoped(invite, enrolled):
    value, path = invite
    req = update(3, "/clear")
    req.effective_message.message_thread_id = 9
    if enrolled:
        assert telegram._telegram_allowed(update(3, "/start " + value), claim_invite=True)
    runtime = object.__new__(AdapterRuntime)
    runtime.event_deduplicator = Mock()
    runtime.coordinator = object.__new__(ConversationCoordinator)
    sessions = runtime.coordinator.sessions = ConversationSessionBuffer()
    scope = telegram.telegram_conversation_key(req, telegram.telegram_identity(req))
    sessions.add(scope, "user", "Earlier question")
    sessions.add(scope, "assistant", "Earlier answer")
    sessions.add("other", "user", "Keep this")
    send = AsyncMock()
    context = SimpleNamespace(application=SimpleNamespace(bot_data={"adapter_runtime": runtime}),
                              bot=SimpleNamespace(id=10, send_message=send))
    asyncio.run(telegram.handle_command(req, context))
    assert sessions.get(scope) == [] and len(sessions.get("other")) == 1
    kwargs = send.await_args.kwargs
    assert kwargs["chat_id"] == 3 and kwargs["message_thread_id"] == 9
    assert "已清空" in kwargs["text"] and "2 則" in kwargs["text"]
    assert ("邀請連結" in kwargs["text"]) == (not enrolled)
    assert path.exists() == enrolled
    assert not telegram._telegram_allowed(update(7, "/tei private"))
    req.update_id += 1
    asyncio.run(telegram.handle_command(req, context))
    assert "原本就是空的" in send.await_args.kwargs["text"]
    if enrolled:
        asyncio.run(telegram.handle_command(update(7, "/clear"), context))
        assert "未執行清除" in send.await_args.kwargs["text"]
