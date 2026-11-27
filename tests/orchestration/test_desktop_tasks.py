"""Task controls stay available during chat, and only explicit keyboard input invokes them."""
import asyncio
from unittest.mock import AsyncMock, Mock, call

from services.core.agent import DesktopSession
from services.core.event_bus import EventBus
from services.voice import desktop_audio


def test_keyboard_task_list_during_chat():
    async def exercise():
        started, finish = asyncio.Event(), asyncio.Event()

        async def chat_turn(*_):
            started.set()
            await finish.wait()

        bus, events = EventBus(), asyncio.Queue()
        bus.subscribe(events.put)
        chat = Mock(handle=AsyncMock(side_effect=chat_turn))
        session = DesktopSession(chat, Mock(), bus)
        session.tasks.call = AsyncMock(return_value=[{"id": "T", "state": "sleeping", "goal": "觀察檔案"}])
        try:
            await session.handle({"type": "chat.send", "payload": {"text": "你好"}})
            await asyncio.wait_for(started.wait(), 2)
            turn = session.turn
            await session.handle({"type": "chat.send", "payload": {"text": "/task list"}})
            event = await asyncio.wait_for(events.get(), 2)
            assert event == {"type": "agent.control_result", "payload": {"message": "sleeping　觀察檔案\nT"}}
            assert call("list", limit=100) in session.tasks.call.await_args_list
            assert session.turn is turn and not turn.done()
            chat.handle.assert_awaited_once_with("你好", bus, session.state)
        finally:
            finish.set()
            await session.close()

    asyncio.run(exercise())


def test_recognized_task_command_goes_only_to_chat(monkeypatch):
    async def exercise():
        recognized = "/task cancel active-task"
        monkeypatch.setattr(desktop_audio, "recognize", AsyncMock(return_value=recognized))
        handled = asyncio.Event()

        async def chat_turn(text, *_, voice_turn):
            assert text == recognized and voice_turn
            handled.set()

        bus, events = EventBus(), asyncio.Queue()
        bus.subscribe(events.put)
        session = DesktopSession(Mock(handle=AsyncMock(side_effect=chat_turn)), Mock(), bus,
                                 experimental_microphone=True)
        session.tasks.call = AsyncMock()
        try:
            for kind, payload in (("voice.capture.begin", {}), ("voice.capture.chunk", {"offset": 0, "data": "AAA="}),
                                  ("voice.capture.end", {})):
                await session.handle({"type": kind, "payload": {"epoch": 1, **payload}})
            await asyncio.wait_for(handled.wait(), 2)
            assert (await events.get()) == {"type": "voice.transcript", "payload": {"epoch": 1, "text": recognized}}
            assert events.empty()
            assert session.tasks.call.await_count == 1
            wake = session.tasks.call.await_args
            assert wake.args == ("wake",) and wake.kwargs["event_key"] == "message" and set(wake.kwargs) == {"event_key", "event_id"}
        finally:
            await session.close()

    asyncio.run(exercise())
