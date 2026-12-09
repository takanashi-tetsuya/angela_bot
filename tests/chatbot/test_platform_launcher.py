"""Exercise Angela's platform entry point with local state and simulated delivery."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from telegram import Update

from packages.protocol.contracts.identity import PlatformIdentity
from scripts import bootstrap_desktop
from services.core.adapters import qq, telegram
from services.core.chatbot import __main__ as platforms, startup
from services.core.chatbot.adapter_registry import ADAPTER_SPECS
from services.core.chatbot.group_floor import GroupFloor
from services.core.chatbot.llm.engine import EngineFactory
from services.core.chatbot.persona import get_persona_names
from services.perception import vision


def test_shell_bot_bootstrap_selects_dependencies_without_godot(monkeypatch):
    monkeypatch.setattr(bootstrap_desktop.sys, "argv", ["bootstrap", "--bot", "--check"])
    monkeypatch.setattr(bootstrap_desktop, "bootstrap_uv", lambda arch: "uv")
    calls = []
    monkeypatch.setattr(bootstrap_desktop, "bootstrap_godot", lambda *args: calls.append("godot"))
    monkeypatch.setattr(bootstrap_desktop.subprocess, "run", lambda args, **kw: calls.append(args))
    monkeypatch.setattr(bootstrap_desktop.subprocess, "check_output", lambda *args, **kw: json.dumps(
        {"enabled": ["discord", "google_chat"], "extras": ["discord", "google-chat"]}))
    monkeypatch.setattr(bootstrap_desktop.os, "execv", lambda python, args: calls.append(args))

    bootstrap_desktop.main()

    assert calls[0] == ["uv", "sync", "--locked", "--inexact", "--python", "3.12"]
    assert calls[1] == [*calls[0], "--extra", "discord", "--extra", "google-chat"]
    assert calls[2][1:] == ["-m", "services.core.chatbot", "--check"]


def test_telegram_and_qq_handlers_use_one_angela_runtime(tmp_path, monkeypatch):
    async def on_loop(function, /, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", on_loop)
    monkeypatch.setattr(platforms, "load_environment", lambda: None)
    monkeypatch.setattr(startup, "PROJECT_ROOT", tmp_path)
    review_requests = []
    model = SimpleNamespace(installed=True, close=AsyncMock())

    async def local_completion(*, json, timeout):
        review_requests.append(json)
        return httpx.Response(200, request=httpx.Request("POST", "http://localhost"), json={
            "model": "local", "choices": [{"message": {"content": '{"decision":"allow"}'},
                                           "finish_reason": "stop"}],
        })

    def unexpected_provider(task):
        raise AssertionError(f"Unexpected configured model call: {task}")

    model.chat_completion = local_completion
    monkeypatch.setattr(vision, "LocalQwenVision", lambda **kwargs: model)
    monkeypatch.setattr(EngineFactory, "create", unexpected_provider)
    for spec in ADAPTER_SPECS:
        monkeypatch.setenv(spec.enable_env, "false")
    for key, value in {
        "ENABLE_TELEGRAM": "true", "TELEGRAM_BOT_TOKEN": "unused", "TELEGRAM_TEST_INVITE": "",
        "TELEGRAM_WHITELIST_ENABLED": "true", "TELEGRAM_ALLOWED_USERS": "71", "TELEGRAM_ALLOWED_CHATS": "",
        "ENABLE_QQ": "true", "QQ_APP_ID": "unused", "QQ_CLIENT_SECRET": "unused",
        "QQ_WHITELIST_ENABLED": "true", "QQ_ALLOWED_USERS": "71", "QQ_ALLOWED_CHATS": "",
        "QQ_ALLOWED_SCOPES": "c2c",
        "SENNMEM_MEMORY_MODE": "baseline", "SENNMEM_KNOWLEDGE_DB": str(tmp_path / "unused.sqlite"),
        "AEVNEMA_DIALOG_DIR": "data/test-dialog", "AEVNEMA_SOCIAL_REASONING": "false", "BOT_DEBOUNCE_WAIT": "0",
    }.items():
        monkeypatch.setenv(key, value)
    for key in ("PERSONA_CONFIG_PATH", "ANGELA_SOURCE_URL", "SENNMEM_DOMAINS_CONFIG", "SENNMEM_PUBLIC_DB", "SENNMEM_USER_DIR",
                "ADAPTER_EVENT_DB_PATH", "ADAPTER_DELIVERY_DB_PATH", "CONVERSATION_INBOX_DIR",
                "USER_MODEL_SETTINGS_PATH", "AEVNEMA_ROLE_STATE_PATH"):
        monkeypatch.delenv(key, raising=False)

    seen = {}
    original_persona = get_persona_names()
    telegram_bot = SimpleNamespace(id=99, username="fixture_bot", send_message=AsyncMock())
    qq_api = SimpleNamespace(send_text=AsyncMock(return_value={}))

    async def exercise():
        done = asyncio.Event()

        async def run_telegram(runtime):
            ctx = SimpleNamespace(bot=telegram_bot, application=SimpleNamespace(bot_data={"adapter_runtime": runtime}))
            # Real Telegram deserialization and command handler, with the network send replaced.
            for sender in (72, 71, 71):
                update = Update.de_json({"update_id": 1, "message": {
                    "message_id": 1, "date": 1, "chat": {"id": sender, "type": "private"},
                    "from": {"id": sender, "is_bot": False, "first_name": "Fixture"}, "text": "/start",
                }}, None)
                await telegram.handle_command(update, ctx)
            assert "アンジェラ・バルザック" in GroupFloor().names
            assert "Arona" not in GroupFloor().prompt
            seen["telegram"] = runtime
            if len(seen) == 2:
                done.set()
            await asyncio.Future()

        async def run_qq(runtime):
            adapter = qq.QQAdapter(qq_api, runtime, app_id="fixture")
            try:
                for sender in ("72", "71", "71"):
                    await adapter.on_message_event("C2C_MESSAGE_CREATE", {
                        "id": "event-1", "content": "/start", "author": {"user_openid": sender},
                    })
                await asyncio.gather(*adapter.dispatcher._tasks.values())
                seen["qq"] = runtime
                if len(seen) == 2:
                    done.set()
                await asyncio.Future()
            finally:
                await adapter.close()

        monkeypatch.setattr(telegram, "start_telegram_adapter", run_telegram)
        monkeypatch.setattr(qq, "start_qq_adapter", run_qq)
        async with asyncio.TaskGroup() as tasks:
            bot = tasks.create_task(platforms.run_adapters(force_local=True))
            await asyncio.wait_for(done.wait(), timeout=5)
            assert seen["telegram"] is seen["qq"]
            for platform in seen:
                identity = PlatformIdentity(platform, "71")
                assert seen[platform].memory.authorize_knowledge_bases(identity, None) == ()
            bot.cancel()
        assert seen["telegram"]._closed

    asyncio.run(exercise())

    assert get_persona_names() == original_persona
    telegram_bot.send_message.assert_awaited_once()
    qq_api.send_text.assert_awaited_once()
    assert telegram_bot.send_message.await_args.kwargs["chat_id"] == 71
    assert telegram_bot.send_message.await_args.kwargs["text"] == qq_api.send_text.await_args.args[2]
    assert "私はアンジェラ" in qq_api.send_text.await_args.args[2]
    assert qq_api.send_text.await_args.kwargs["reply_to"] == "event-1"
    assert len(review_requests) == 1
    request = review_requests[0]
    assert request["response_format"]["json_schema"]["name"] == "qq_topic_decision"
    assert json.loads(request["messages"][-1]["content"])["candidate_reply"] == qq_api.send_text.await_args.args[2]
    model.close.assert_awaited_once()
