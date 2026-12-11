import asyncio
import json

from websockets.asyncio.client import connect

from angela.surfaces.desktop.server import DesktopServer

from .conftest import FakeLLM, respond
from .helpers import build_app


async def receive_until(ws, kind):
    while True:
        packet = json.loads(await asyncio.wait_for(ws.recv(), 5))
        if packet["type"] == kind:
            return packet["payload"]


async def test_handshake_and_chat(config, memory):
    app = build_app(config, FakeLLM(respond("やっほー", "excited", "walk")), memory)
    server = DesktopServer(app.assistant, "secret", port=0)
    port = await server.start()
    try:
        async with connect(f"ws://127.0.0.1:{port}/") as ws:
            await ws.send(json.dumps({"type": "session.hello", "payload": {"token": "secret"}}))
            assert json.loads(await ws.recv()) == {"type": "session.ready", "payload": {}}
            await ws.send(json.dumps({"type": "chat.send", "payload": {"text": "hi"}}))
            assert (await receive_until(ws, "avatar.state")) == {"state": "thinking"}
            assert (await receive_until(ws, "avatar.emotion")) == {"emotion": "excited"}
            assert (await receive_until(ws, "chat.reply")) == {"text": "やっほー"}
            assert "desktop" in app.assistant.s.notifier.pushes
    finally:
        await server.close()


async def test_wrong_token_is_rejected(config, memory):
    app = build_app(config, FakeLLM(), memory)
    server = DesktopServer(app.assistant, "secret", port=0)
    port = await server.start()
    try:
        async with connect(f"ws://127.0.0.1:{port}/") as ws:
            await ws.send(json.dumps({"type": "session.hello", "payload": {"token": "nope"}}))
            await asyncio.wait_for(ws.wait_closed(), 5)
            assert ws.close_code == 1008
    finally:
        await server.close()
