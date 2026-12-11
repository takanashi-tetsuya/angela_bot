import asyncio
import json

from websockets.asyncio.client import connect

from angela.conversation.commands import run
from angela.domain import Identity, Inbound, Voice
from angela.surfaces.desktop.server import DesktopServer

from .conftest import FakeLLM, RecordingChannel, call, respond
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


async def hello(port):
    ws = await connect(f"ws://127.0.0.1:{port}/")
    await ws.send(json.dumps({"type": "session.hello", "payload": {"token": "secret"}}))
    assert json.loads(await ws.recv())["type"] == "session.ready"
    return ws


async def test_replies_are_spoken_when_reading_aloud(config, memory):
    from .test_voice import FakeEngine

    app = build_app(config, FakeLLM(respond("おはよう。", "happy")), memory)
    engine = FakeEngine()
    server = DesktopServer(app.assistant, "secret", port=0, engine=engine)
    port = await server.start()
    try:
        ws = await hello(port)
        await ws.send(json.dumps({"type": "voice.configure", "payload": {"epoch": 1, "enabled": True, "stream": True}}))
        await ws.send(json.dumps({"type": "chat.send", "payload": {"text": "hi"}}))
        assert (await receive_until(ws, "chat.reply")) == {"text": "おはよう。"}
        while True:
            packet = json.loads(await asyncio.wait_for(ws.recv(), 5))
            kind, payload = packet["type"], packet["payload"]
            if kind == "voice.playback.chunk":
                import base64
                end = payload["offset"] + len(base64.b64decode(payload["data"]))
                await ws.send(json.dumps({"type": "voice.playback.ack", "payload": {"epoch": 1, "offset": end}}))
            if kind == "voice.playback.done":
                break
        assert engine.spoken == [("おはよう。", "happy", 0.75)]
        await ws.close()
    finally:
        await server.close()


async def test_core_chooses_each_voice_without_changing_the_face_or_text_only_tools(config):
    from .test_voice import FakeEngine, wait_for

    llm = FakeLLM(call("respond", text="おやすみ。", emotion="happy", voice="sad", voice_intensity=0.4),
                  respond("オフライン"), respond("はい"))
    app = build_app(config, llm)
    engine = FakeEngine()
    server = DesktopServer(app.assistant, "secret", engine=engine)
    port = await server.start()
    try:
        ws = await hello(port)
        await ws.send(json.dumps({"type": "voice.configure", "payload": {"epoch": 2, "enabled": True}}))
        await ws.send(json.dumps({"type": "chat.send", "payload": {"text": "smile but sound sad"}}))
        assert await receive_until(ws, "avatar.emotion") == {"emotion": "happy"}
        performance = (await receive_until(ws, "voice.playback.begin"))["performance"]
        assert performance["emotion"] == "happy" and performance["intensity"] == 0.75
        assert engine.spoken == [("おやすみ。", "sad", 0.4)]
        listing = await run(app.assistant, "/voices", "desktop")
        assert all(style in listing for style in engine.options().styles)
        assert len(llm.requests) == 1
        for tool in llm.requests[0]["tools"]:
            if tool["function"]["name"] in ("respond", "send_message"):
                params = tool["function"]["parameters"]
                assert params["properties"]["voice"]["enum"] == list(engine.options().styles)
                assert "speaker" not in params["properties"]
                assert params["properties"]["voice_intensity"]["maximum"] == 1
                assert "voice" in params["required"]
        await app.assistant.handle(Inbound(Identity("telegram", "42"), "hi"), RecordingChannel())
        await ws.send(json.dumps({"type": "voice.configure", "payload": {"epoch": 3, "enabled": False}}))
        await ws.send(json.dumps({"type": "chat.send", "payload": {"text": "hello"}}))
        await receive_until(ws, "chat.reply")
        assert llm.requests[1]["tools"] == llm.requests[2]["tools"]
        assert "voice_intensity" not in str(llm.requests[1]["tools"])
        assert len(engine.spoken) == 1
        await ws.close()
        await wait_for(lambda: not server.clients)
        ws = await hello(port)
        await ws.send(json.dumps({"type": "voice.configure", "payload": {"epoch": 1, "enabled": True}}))
        await wait_for(lambda: app.assistant.voices == engine.options())
        await ws.close()
        await wait_for(lambda: app.assistant.voices is None)
    finally:
        await server.close()
        await app.close()


async def test_independent_progress_and_reply_voices(config):
    from .test_voice import FakeEngine

    llm = FakeLLM(call("send_message", text="待って", voice="surprised", voice_intensity=1),
                  call("respond", text="できた", emotion="happy", voice="neutral"))
    app = build_app(config, llm)
    app.assistant.voices = FakeEngine().options()
    channel = RecordingChannel("desktop")
    await app.assistant.handle(Inbound(Identity("desktop", "owner"), "進捗は？"), channel)
    assert [r.voice for r in channel.presented] == [Voice("surprised", 1), Voice("neutral", 0)]
    assert llm.requests[0]["tools"] == llm.requests[1]["tools"]
    await app.close()


async def test_microphone_support_is_announced(config, memory):
    from .test_voice import FakeRecognizer

    app = build_app(config, FakeLLM(), memory)
    server = DesktopServer(app.assistant, "secret", port=0, recognizer=FakeRecognizer())
    port = await server.start()
    try:
        ws = await hello(port)
        assert json.loads(await ws.recv()) == {"type": "voice.live.supported", "payload": {}}
        await ws.close()
    finally:
        await server.close()


async def test_a_failed_model_call_still_answers(config, memory):
    app = build_app(config, FakeLLM(), memory)       # the script is empty, so the model call fails
    server = DesktopServer(app.assistant, "secret", port=0)
    port = await server.start()
    try:
        ws = await hello(port)
        await ws.send(json.dumps({"type": "chat.send", "payload": {"text": "hi"}}))
        payload = await receive_until(ws, "chat.reply")
        assert payload["text"]
        await ws.close()
    finally:
        await server.close()


async def test_she_wanders_when_idle(config, memory, monkeypatch):
    import angela.surfaces.desktop.server as module

    monkeypatch.setattr(module.random, "uniform", lambda low, high: 0.0005)   # about 30 ms
    app = build_app(config, FakeLLM(), memory)
    server = DesktopServer(app.assistant, "secret", port=0, wander_minutes=[1, 2])
    port = await server.start()
    try:
        ws = await hello(port)
        assert (await receive_until(ws, "avatar.action")) == {"action": "walk"}
        await ws.close()
    finally:
        await server.close()
