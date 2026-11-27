"""The chat input proposes an L2 operation; the independent service owns the write."""
import asyncio
from unittest.mock import AsyncMock, Mock

from websockets.asyncio.client import connect

from services.core.agent import DesktopAgent
from services.core.event_bus import decode_message, encode_message


def test_transcribed_development_command_stays_in_chat():
    from services.core.agent import DesktopSession
    from services.core.event_bus import EventBus

    async def exercise():
        chat, gateway = AsyncMock(), Mock()
        session = DesktopSession(chat, gateway, EventBus(), mock=True)
        try:
            transcript = "/dev 讀取 notes.md"
            await session.voice.submit_text(transcript)
            await session.turn
            chat.handle.assert_awaited_once_with(transcript, session.bus, session.state, voice_turn=True)
            gateway.request.assert_not_called()
        finally:
            await session.close()

    asyncio.run(exercise())


def test_chat_development_proposal_needs_an_approval_for_each_write(tmp_path, monkeypatch):
    monkeypatch.setenv("ANGELA_HOME", str(tmp_path))
    monkeypatch.delenv("ANGELA_GUARDIAN_PORT", raising=False)

    async def exercise():
        agent = DesktopAgent("dev-integration", mock=True)
        port = await agent.start(0)
        try:
            async with connect(f"ws://127.0.0.1:{port}", proxy=None) as peer:
                async def send(kind, **payload):
                    await peer.send(encode_message({"type": kind, "payload": payload}))

                async def until(kind):
                    while True:
                        item = decode_message(await asyncio.wait_for(peer.recv(), 10))
                        assert item["type"] != "error", item
                        if item["type"] == kind:
                            return item["payload"]

                await send("session.hello", token="dev-integration")
                await until("session.ready")
                wanted = tmp_path / "tool_workspace/notes.md"
                for decision in (False, True):
                    await send("chat.send", text="/dev 寫入 notes.md hello")
                    preview = await until("tool.approval_requested")
                    assert preview["level"] == "L2" and "hello" in preview["argv"]
                    assert not wanted.exists()
                    await send("tool.approval", request_id=preview["request_id"], approved=decision)
                    result = await until("tool.result")
                    assert result["status"] == ("ok" if decision else "denied")
                assert wanted.read_text() == "hello"

                await send("chat.send", text="/dev 讀取 notes.md")
                result = await until("tool.result")
                assert (result["level"], result["output"]) == ("L0", "hello")
        finally:
            await agent.close()

    asyncio.run(exercise())
