"""Telegram: private chat with the owner, text and photos, plus proactive messages."""
from __future__ import annotations

import asyncio
import os
from contextlib import AsyncExitStack

from angela.domain import Reply

from ._support import AdapterRuntime, DebouncedDispatcher, PlatformIdentity, setup_logger, split_message

logger = setup_logger(__name__)

MESSAGE_LIMIT = 4096
MAX_IMAGE_BYTES = 10 * 1024 * 1024

try:
    from telegram import Update
    from telegram.constants import ChatAction, ChatType
    from telegram.ext import Application, ApplicationBuilder, ContextTypes, MessageHandler, filters

    _AVAILABLE = True
except ModuleNotFoundError:
    _AVAILABLE = False


def telegram_identity(user) -> PlatformIdentity:
    name = " ".join(part for part in (user.first_name, user.last_name) if part) or user.username or str(user.id)
    return PlatformIdentity("telegram", str(user.id), name)


class TelegramAdapter:
    def __init__(self, runtime: AdapterRuntime, application: Application) -> None:
        self.runtime = runtime
        self.application = application
        self.dispatcher = DebouncedDispatcher(runtime)

    async def on_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.effective_message
        user = update.effective_user
        chat = update.effective_chat
        if message is None or user is None or chat is None or user.is_bot:
            return
        if chat.type != ChatType.PRIVATE or not self.runtime.assistant.is_owner("telegram", str(user.id)):
            return
        text = message.text or message.caption or ""
        images: list[tuple[bytes, str]] = []
        if message.photo:
            photo = message.photo[-1]
            if photo.file_size and photo.file_size > MAX_IMAGE_BYTES:
                text += "\n[The image was too large to read.]"
            else:
                remote = await context.bot.get_file(photo.file_id)
                images.append((bytes(await remote.download_as_bytearray()), "image/jpeg"))
        bot = context.bot
        chat_id = chat.id

        async def send_text(value: str) -> None:
            for chunk in split_message(value, MESSAGE_LIMIT):
                await bot.send_message(chat_id, chunk)

        typing_task: asyncio.Task | None = None

        async def set_typing(active: bool) -> None:
            nonlocal typing_task
            if active and typing_task is None:
                async def keep_typing() -> None:
                    while True:
                        await bot.send_chat_action(chat_id, ChatAction.TYPING)
                        await asyncio.sleep(4.5)
                typing_task = asyncio.create_task(keep_typing())
            elif not active and typing_task is not None:
                typing_task.cancel()
                typing_task = None

        self.dispatcher.submit(conversation_key=str(chat_id), identity=telegram_identity(user), text=text,
                               send_text=send_text, set_typing=set_typing, images=images,
                               event_id=str(update.update_id), event_scope=str(bot.id))

    async def push(self, reply: Reply) -> None:
        owners = self.runtime.assistant.s.config.owner.ids.get("telegram", [])
        if not owners:
            raise RuntimeError("no Telegram owner id configured")
        for chunk in split_message(reply.text, MESSAGE_LIMIT):
            await self.application.bot.send_message(int(owners[0]), chunk)


async def start_telegram_adapter(runtime: AdapterRuntime) -> None:
    if not _AVAILABLE:
        raise RuntimeError("Telegram needs python-telegram-bot; install angela[telegram]")
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise ValueError("TELEGRAM_BOT_TOKEN must be configured")
    application = ApplicationBuilder().token(token).build()
    updater = application.updater
    if updater is None:
        raise RuntimeError("Telegram updater is unavailable")
    adapter = TelegramAdapter(runtime, application)
    application.add_handler(MessageHandler(filters.TEXT | filters.PHOTO, adapter.on_message))
    notifier = runtime.assistant.s.notifier
    async with application, AsyncExitStack() as cleanup:
        cleanup.push_async_callback(adapter.dispatcher.close)
        await application.start()
        cleanup.push_async_callback(application.stop)
        try:
            await updater.start_polling(drop_pending_updates=False)
            notifier.register_push("telegram", adapter.push)
            logger.info("Telegram is connected")
            await asyncio.Event().wait()
        finally:
            notifier.unregister_push("telegram")
            # The updater may already be running if startup was interrupted.
            if updater.running:
                await updater.stop()
