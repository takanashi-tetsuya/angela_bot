import asyncio
import logging

import pytest

from angela.app import serve
from angela.surfaces.platforms import registry

from .conftest import FakeLLM, make_config
from .helpers import build_app


async def interrupt_bot(tmp_path, started):
    app = build_app(make_config(tmp_path, platforms={"enabled": ["telegram"]}), FakeLLM())
    task = asyncio.create_task(serve(app))
    try:
        await asyncio.wait_for(started.wait(), 3)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
    assert not app.assistant.s.notifier.pushes


async def test_ctrl_c_does_not_cancel_platform_cleanup_twice(tmp_path, monkeypatch):
    started = asyncio.Event()
    closed = asyncio.Event()

    async def platform(runtime):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.01)  # A slower platform is still closing when its siblings exit.
            closed.set()

    monkeypatch.setattr(registry, "starter", lambda name: platform)
    await interrupt_bot(tmp_path, started)
    assert closed.is_set()


@pytest.mark.parametrize("interrupt_at", ["deleteWebhook", "getUpdates"])
async def test_telegram_shutdown(tmp_path, monkeypatch, caplog, interrupt_at):
    request = pytest.importorskip("telegram.request")
    started = asyncio.Event()
    released = asyncio.Event()
    confirmed = []

    async def post(self, url, request_data, **kwargs):
        method = url.rsplit("/", 1)[-1]
        if method == "getMe":
            return 200, b'{"ok":true,"result":{"id":123,"first_name":"Test","is_bot":true}}'
        if method == "deleteWebhook" and interrupt_at != method:
            return 200, b'{"ok":true,"result":true}'
        if method == "getUpdates":
            params = request_data.parameters
            if not params["timeout"]:
                # The final acknowledgment needs the long poll's only connection.
                await asyncio.wait_for(released.wait(), 0.5)
                confirmed.append(params["offset"])
                return 200, b'{"ok":true,"result":[]}'
            if not params["offset"]:
                return 200, b'{"ok":true,"result":[{"update_id":7}]}'
        assert method == interrupt_at
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            released.set()

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:test")
    monkeypatch.setattr(request.HTTPXRequest, "do_request", post)
    await interrupt_bot(tmp_path, started)
    assert released.is_set()
    assert confirmed == ([8] if interrupt_at == "getUpdates" else [])
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]
