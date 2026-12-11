"""Exercise the Godot wire protocol through an actual localhost socket and the chat adapter."""
import asyncio
from contextlib import asynccontextmanager

import pytest

from services.core.agent import DesktopAgent, HOST
from services.core.event_bus import MAX_FRAME_BYTES, decode_event, encode_event
from services.tool_gateway.server import GatewaySession


class Client:
    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer

    async def send(self, kind, **payload):
        self.writer.write(encode_event({"type": kind, "payload": payload}))
        await self.writer.drain()

    async def receive(self, expected):
        event = decode_event(await asyncio.wait_for(self.reader.readline(), timeout=5))
        assert event["type"] == expected, event
        return event["payload"]


@asynccontextmanager
async def connect(port, token="test-token"):
    reader, writer = await asyncio.open_connection(HOST, port)
    client = Client(reader, writer)
    try:
        await client.send("session.hello", token=token)
        yield client
    finally:
        writer.close()
        await writer.wait_closed()


def test_chat_and_tools_share_transport_and_have_separate_authority(tmp_path, monkeypatch):
    monkeypatch.setenv("ANGELA_HOME", str(tmp_path))
    monkeypatch.delenv("ANGELA_GUARDIAN_PORT", raising=False)

    async def exercise():
        proceed = asyncio.Event()
        turns = []
        runtimes = []

        class Runtime:
            async def handle_message(self, message, delivery):
                turns.append((message.identity.key, message.session_key, message.text))
                await proceed.wait()
                await delivery.send_text("一起去散步吧。")
                return True

            async def close(self):
                self.closed = True

        async def create_runtime():
            runtime = Runtime()
            runtimes.append(runtime)
            return runtime

        gateway = lambda: GatewaySession(audit_path=tmp_path / "audit.jsonl")
        for run in range(2):
            agent = DesktopAgent("test-token", transport="jsonl", runtime_factory=create_runtime, gateway_factory=gateway)
            port = await agent.start(0)
            try:
                async with connect(port) as first, connect(port) as second:
                    await first.receive("session.ready")
                    await second.receive("session.ready")
                    assert len(runtimes) == run
                    await first.send("tool.request", name="write_file", arguments={"path": "note.txt", "content": "preview"})
                    preview = await first.receive("tool.approval_requested")
                    request_id = preview["request_id"]
                    await second.send("tool.approval", request_id=request_id, approved=False)
                    await second.receive("error")
                    await first.send("chat.send", text="你好")
                    assert (await first.receive("avatar.state"))["expression"] == "thinking"
                    await first.send("tool.approval", request_id=request_id, approved=False)
                    assert (await first.receive("tool.result"))["status"] == "denied"
                    proceed.set()
                    assert (await first.receive("avatar.state"))["animation"] == "talk"
                    assert (await first.receive("chat.reply"))["text"] == "一起去散步吧。"
                    assert (await first.receive("avatar.state"))["expression"] == "neutral"
            finally:
                await agent.close()
            assert runtimes[run].closed
            proceed.clear()
        assert turns == [("desktop:local", "desktop:local:session:default", "你好")] * 2

    asyncio.run(exercise())


def test_authentication_frame_limits_and_gateway_io_errors():
    async def exercise():
        class UnavailableGateway:
            def request(self, _name):
                raise OSError("operator-private path")

            def close(self):
                pass

        async def unexpected_model():
            pytest.fail("The model should only start when a user sends a chat message")

        agent = DesktopAgent("test-token", transport="jsonl", gateway_factory=UnavailableGateway, runtime_factory=unexpected_model)
        port = await agent.start(0)
        try:
            async with connect(port, token="wrong") as client:
                await client.receive("error")
                assert await client.reader.read() == b""
            async with connect(port) as client:
                await client.receive("session.ready")
                await client.send("tool.request", name="utc_time")
                assert "operator-private" not in (await client.receive("error"))["message"]
                client.writer.write(b"x" * (MAX_FRAME_BYTES + 1) + b"\n")
                await client.writer.drain()
                await client.receive("error")
                assert await client.reader.read() == b""
        finally:
            await agent.close()

    asyncio.run(exercise())


@pytest.mark.parametrize("frame", [
    b'{"type":"session.ready","type":"session.ready","payload":{}}\n',
    b'{"type":"avatar.state","payload":{"mouth_open":NaN}}\n',
    b'{"type":"avatar.state","payload":{"mouth_open":Infinity}}\n',
    b'{"type":"avatar.state","payload":{"mouth_open":1e9999}}\n',
])
def test_event_decoder_requires_unambiguous_finite_json(frame):
    with pytest.raises(ValueError):
        decode_event(frame)


def test_shutdown_disconnects_idle_client_and_releases_pending_turn():
    async def exercise():
        started, cancelled = asyncio.Event(), asyncio.Event()

        class Runtime:
            async def handle_message(self, message, delivery):
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()

            async def close(self):
                assert cancelled.is_set()

        async def create_runtime():
            return Runtime()

        agent = DesktopAgent("test-token", transport="jsonl", runtime_factory=create_runtime)
        port = await agent.start(0)
        async with connect(port) as idle, connect(port) as busy:
            await idle.receive("session.ready")
            await busy.receive("session.ready")
            await busy.send("chat.send", text="你好")
            await busy.receive("avatar.state")
            await asyncio.wait_for(started.wait(), timeout=5)
            await asyncio.wait_for(agent.close(), timeout=5)
            assert await idle.reader.read() == b""

    asyncio.run(exercise())
