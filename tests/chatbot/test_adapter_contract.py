"""Exercise the common ingress contract and delivery identity offline."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from packages.protocol.contracts.identity import PlatformIdentity
from services.core.adapters import telegram
from services.core.chatbot import console
from services.core.chatbot.adapter_support import (
    AdapterDelivery, AdapterMessage, AdapterRuntime, DebouncedDispatcher,
)
from services.core.chatbot.conversation import ConversationSessionBuffer
from services.core.chatbot.delivery import DeliveryLedger
from services.core.chatbot.event_dedup import EventClaim, PersistentEventDeduplicator
from tests.chatbot.test_telegram_clear_ordering import update


def test_keyword_entry_point_forwards_to_common_contract():
    identity = PlatformIdentity("desktop", "local")
    claim = EventClaim("desktop", "client", "1")
    send, typing, presentation = AsyncMock(), AsyncMock(), AsyncMock()
    runtime = AdapterRuntime.__new__(AdapterRuntime)
    handler = AsyncMock(return_value=True)

    with patch.object(AdapterRuntime, "handle_message", handler):
        handled = asyncio.run(runtime.process_message(
            identity=identity, text="hello", send_text=send, set_typing=typing,
            images=[(b"image", "image/png")], event_claims=[claim],
            public_group_context="context", voice_turn=True, on_presentation=presentation,
        ))
    assert handled
    message, delivery = handler.await_args.args
    assert message == AdapterMessage(
        identity=identity, text="hello", images=((b"image", "image/png"),), event_claims=(claim,),
        public_group_context="context", voice_turn=True,
    )
    assert message.session_key == identity.key
    assert delivery == AdapterDelivery(send_text=send, set_typing=typing, on_presentation=presentation)


def test_console_uses_the_common_contract_and_closes_on_unconfirmed_delivery():
    received, printed = [], []

    async def handle(message, delivery):
        received.append(message)
        if message.text == "fail":
            return False
        await delivery.send_text("console reply")
        return True

    runtime = SimpleNamespace(handle_message=handle, close=AsyncMock())
    options = SimpleNamespace(user_id="alice", session="demo", message=["hello", "fail", "ignored"])
    with patch.object(AdapterRuntime, "create", AsyncMock(return_value=runtime)):
        result = asyncio.run(console._run_session(options, None, printed.append))
    assert result == 1
    assert [message.text for message in received] == ["hello", "fail"]
    assert all(message.session_key == "console:alice:session:demo" for message in received)
    assert printed == ["console reply"]
    runtime.close.assert_awaited_once()


def test_debounced_batches_keep_the_latest_transport_callbacks():
    async def run():
        started, release = asyncio.Event(), asyncio.Event()
        handled = []
        sends = [AsyncMock() for _ in range(4)]
        typing = [AsyncMock() for _ in range(4)]
        acknowledged = []

        async def handle(message, delivery):
            handled.append(message.text)
            if len(handled) == 1:
                started.set()
                await release.wait()
            await delivery.set_typing(True)
            await delivery.send_text(message.text)
            return True

        dispatcher = DebouncedDispatcher(SimpleNamespace(handle_message=handle), wait_seconds=0)
        identity = PlatformIdentity("discord", "alice")

        def submit(index, text):
            return dispatcher.submit(
                conversation_key="room", identity=identity, text=text,
                send_text=sends[index], set_typing=typing[index],
                on_delivered=(lambda: acknowledged.append(index)) if index != 3 else None,
            )

        try:
            assert submit(0, "one")
            assert submit(1, "two")
            await asyncio.wait_for(started.wait(), 1)
            assert submit(2, "three")
            assert submit(3, "four")
            release.set()
            await asyncio.wait_for(asyncio.gather(*dispatcher._tasks.values()), 1)
            assert handled == ["one\ntwo", "three\nfour"]
            sends[0].assert_not_awaited()
            sends[1].assert_awaited_once_with("one\ntwo")
            sends[2].assert_not_awaited()
            sends[3].assert_awaited_once_with("three\nfour")
            assert [callback.await_count for callback in typing] == [0, 1, 0, 1]
            assert acknowledged == [1]
        finally:
            await dispatcher.close()

    asyncio.run(run())


def test_dispatcher_never_merges_two_identities_with_the_same_conversation_key():
    async def run():
        async def handle(message, delivery):
            await delivery.send_text(f"{message.identity.platform_user_id}: {message.text}")
            return True

        dispatcher = DebouncedDispatcher(SimpleNamespace(handle_message=handle), wait_seconds=0)
        alice, bob = AsyncMock(), AsyncMock()
        try:
            for user, send, text in (("alice", alice, "first"), ("bob", bob, "second")):
                assert dispatcher.submit(
                    identity=PlatformIdentity("discord", user), conversation_key="room",
                    text=text, send_text=send,
                )
            await asyncio.wait_for(asyncio.gather(*dispatcher._tasks.values()), 1)
            alice.assert_awaited_once_with("alice: first")
            bob.assert_awaited_once_with("bob: second")
        finally:
            await dispatcher.close()

    asyncio.run(run())


def test_telegram_links_every_event_and_isolates_a_prepared_retry(tmp_path, monkeypatch):
    monkeypatch.setenv("BOT_DEBOUNCE_WAIT", "0")
    monkeypatch.setenv("TELEGRAM_WHITELIST_ENABLED", "false")
    monkeypatch.delenv("TELEGRAM_TEST_INVITE", raising=False)
    monkeypatch.delenv("ANGELA_TELEGRAM_MIND_USER_ID", raising=False)

    async def run():
        events = PersistentEventDeduplicator(tmp_path / "events.sqlite")
        ledger = DeliveryLedger(tmp_path / "delivery.sqlite")
        handle = AsyncMock(return_value=SimpleNamespace(text="new reply", memory=SimpleNamespace(error=None)))
        runtime = AdapterRuntime(
            memory=SimpleNamespace(close=AsyncMock()), journal=None,
            model_settings_store=None, coordinator=SimpleNamespace(handle=handle, sessions=ConversationSessionBuffer()),
            vision_engine=None, semaphore=asyncio.Semaphore(1), event_deduplicator=events, delivery_ledger=ledger,
        )
        send = AsyncMock()
        context = SimpleNamespace(application=SimpleNamespace(bot_data={"adapter_runtime": runtime}),
                                  bot=SimpleNamespace(id=776, username="fixture", send_message=send,
                                                      send_chat_action=AsyncMock()))
        retry = update("already processed", 21)
        identity = telegram.telegram_identity(retry)
        session = telegram.telegram_conversation_key(retry, identity)
        original = ledger.prepare(
            ledger.payload(identity, session, "already processed", "saved reply", commit=False),
            (EventClaim("telegram", "776", "21"),),
        )
        try:
            await telegram.handle_message(update("first", 22), context)
            await telegram.handle_message(update("second", 23), context)
            pending = telegram.user_debounce_tasks[session]
            await telegram.handle_message(retry, context)
            await asyncio.wait_for(pending, 1)
            assert ledger.get(original["id"])["state"] == "committed"
            a = ledger.find((EventClaim("telegram", "776", "22"),))
            b = ledger.find((EventClaim("telegram", "776", "23"),))
            assert a["id"] == b["id"] != original["id"]
            assert a["state"] == "committed"
            assert sorted(call.kwargs["text"] for call in send.await_args_list) == ["new reply", "saved reply"]
            assert handle.await_count == 1
            assert handle.await_args.kwargs["text"] == "first\nsecond"
        finally:
            await runtime.close()

    asyncio.run(run())


def test_new_telegram_events_do_not_cancel_an_active_batch(monkeypatch):
    monkeypatch.setenv("BOT_DEBOUNCE_WAIT", "0")
    monkeypatch.setenv("TELEGRAM_WHITELIST_ENABLED", "false")
    monkeypatch.delenv("TELEGRAM_TEST_INVITE", raising=False)
    monkeypatch.delenv("ANGELA_TELEGRAM_MIND_USER_ID", raising=False)

    async def run():
        started, release = asyncio.Event(), asyncio.Event()
        handled = []

        async def handle(message, delivery):
            if message.text == "active":
                started.set()
                await release.wait()
            handled.append(message.text)
            return True

        events = SimpleNamespace(claim=EventClaim, complete=lambda _: None, release=lambda _: None)
        runtime = SimpleNamespace(handle_message=handle, event_deduplicator=events)
        context = SimpleNamespace(application=SimpleNamespace(bot_data={"adapter_runtime": runtime}),
                                  bot=SimpleNamespace(id=777, username="fixture", send_chat_action=AsyncMock()))
        first = update("active", 31)
        session = telegram.telegram_conversation_key(first, telegram.telegram_identity(first))
        await telegram.handle_message(first, context)
        await asyncio.wait_for(started.wait(), 1)
        await telegram.handle_message(update("queued", 32), context)
        await asyncio.sleep(0)
        await telegram.handle_message(update("also queued", 33), context)
        release.set()
        await asyncio.wait_for(telegram.user_debounce_tasks[session], 1)
        assert handled == ["active", "queued\nalso queued"]

    asyncio.run(run())


def test_telegram_passes_downloaded_photo_as_bytes(monkeypatch):
    monkeypatch.setenv("BOT_DEBOUNCE_WAIT", "0")
    monkeypatch.setenv("TELEGRAM_WHITELIST_ENABLED", "false")
    monkeypatch.delenv("TELEGRAM_TEST_INVITE", raising=False)
    monkeypatch.delenv("ANGELA_TELEGRAM_MIND_USER_ID", raising=False)

    async def run():
        handle = AsyncMock(return_value=True)
        events = SimpleNamespace(claim=EventClaim, complete=lambda _: None, release=lambda _: None)
        runtime = SimpleNamespace(handle_message=handle, event_deduplicator=events)
        remote = SimpleNamespace(download_as_bytearray=AsyncMock(return_value=bytearray(b"photo")))
        bot = SimpleNamespace(id=779, get_file=AsyncMock(return_value=remote), send_chat_action=AsyncMock())
        context = SimpleNamespace(bot=bot, application=SimpleNamespace(bot_data={"adapter_runtime": runtime}))
        incoming = update("", 34)
        incoming.message.photo = [SimpleNamespace(file_id="fixture", file_size=5)]
        session = telegram.telegram_conversation_key(incoming, telegram.telegram_identity(incoming))
        await telegram.handle_message(incoming, context)
        await asyncio.wait_for(telegram.user_debounce_tasks[session], 1)
        bot.get_file.assert_awaited_once_with("fixture")
        assert handle.await_args.args[0].images == ((b"photo", "image/jpeg"),)

    asyncio.run(run())
