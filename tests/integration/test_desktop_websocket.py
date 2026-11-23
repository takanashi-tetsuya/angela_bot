"""Exercise semantic messages and transport limits using the same WS endpoint as Godot."""
import asyncio
from contextlib import asynccontextmanager

import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from services.core.agent import DesktopAgent
from services.core.event_bus import MAX_FRAME_BYTES, decode_message, encode_message


@asynccontextmanager
async def running(**options):
    agent = DesktopAgent("本機測試", **options)
    port = await agent.start(0)
    try:
        yield f"ws://127.0.0.1:{port}/"
    finally:
        await agent.close()


def message(kind, **payload):
    return encode_message({"type": kind, "payload": payload})


async def receive(peer):
    return decode_message(await asyncio.wait_for(peer.recv(), timeout=5))


async def hello(peer, token="本機測試"):
    await peer.send(message("session.hello", token=token))
    return (await receive(peer))["type"]


async def turn(peer, text):
    # A fragmented WebSocket text message, reassembled by the transport before JSON validation.
    request = message("chat.send", text=text)
    await peer.send([request[:10], request[10:]])
    events = []
    while True:
        event = await receive(peer)
        if event["type"] == "error":
            pytest.fail(event["payload"]["message"])
        events.append(event)
        if event == {"type": "avatar.action", "payload": {"action": "idle"}}:
            return events


def test_mock_uses_application_protocol_and_never_needs_model_credentials():
    async def exercise():
        async with running(mock=True) as url, connect(url, proxy=None) as peer:
            assert await hello(peer) == "session.ready"
            for command, expected in [("/action walk", ("avatar.action", {"action": "walk"})),
                                      ("/emotion happy", ("avatar.emotion", {"emotion": "happy"}))]:
                events = [(e["type"], e["payload"]) for e in await turn(peer, command)]
                assert ("avatar.state", {"state": "thinking"}) in events
                assert expected in events
                kinds = [kind for kind, _ in events]
                assert kinds.index("speech.start") < kinds.index("chat.reply") < kinds.index("speech.end")
                assert kinds.count("speech.start") == kinds.count("speech.end") == 1
                assert not any(kind.startswith("tool.") for kind in kinds)

    asyncio.run(exercise())


def test_websocket_requires_native_local_endpoint_authentication_and_text():
    async def exercise():
        async with running(mock=True) as url:
            with pytest.raises(InvalidStatus):
                async with connect(url, origin="https://example.org", proxy=None):
                    pass
            with pytest.raises(InvalidStatus):
                async with connect(url + "other", proxy=None):
                    pass
            async with connect(url, proxy=None) as peer:
                assert await hello(peer, token="wrong") == "error"
                with pytest.raises(ConnectionClosed):
                    await peer.recv()
            async with connect(url, proxy=None) as peer:
                assert await hello(peer) == "session.ready"
                await peer.send(message("avatar.action", action="walk"))
                assert (await receive(peer))["type"] == "error"
                await peer.send(message("chat.send", text="hello").encode())
                assert (await receive(peer))["type"] == "error"
                with pytest.raises(ConnectionClosed):
                    await peer.recv()
            async with connect(url, proxy=None) as peer:
                assert await hello(peer) == "session.ready"
                await peer.send("x" * (MAX_FRAME_BYTES + 1))
                with pytest.raises(ConnectionClosed):
                    await peer.recv()
                assert peer.close_code == 1009

    asyncio.run(exercise())


def test_approved_chatbot_reaction_reaches_desktop_without_private_planner_text(tmp_path):
    from packages.plugins.psychology import SocialReasoner
    from tests.psychology.test_role_state_integration import make_runtime
    from tests.psychology.test_social_reasoning import FakeEngine

    async def exercise():
        runtime, _, _, _, _ = make_runtime(tmp_path)
        plan = {"hint": "private planning", "refs": ["T1"], "emotion": "surprised", "action": "remind"}
        engine = FakeEngine(plan)
        runtime.coordinator.social_reasoner = SocialReasoner(engine)

        async def factory():
            return runtime

        async with running(runtime_factory=factory) as url, connect(url, proxy=None) as peer:
            assert await hello(peer) == "session.ready"
            rows = await turn(peer, "你好")
            assert {"type": "avatar.emotion", "payload": {"emotion": "surprised"}} in rows
            assert {"type": "avatar.action", "payload": {"action": "remind"}} in rows
            assert any(e["type"] == "chat.reply" for e in rows)
            assert "private planning" not in repr(rows)
            assert "For this desktop turn" in engine.calls[0]["system_prompt"]

    asyncio.run(exercise())


def test_behavior_context_is_opt_in_and_contains_only_presentation_data():
    from packages.protocol.events import validate_event

    async def exercise():
        headers = {"X-Angela-Features": "avatar.behavior"}
        async with running(mock=True) as url:
            for features in (None, headers):
                async with connect(url, proxy=None, additional_headers=features) as peer:
                    assert await hello(peer) == "session.ready"
                    received = await turn(peer, "/emotion happy")
                    contexts = [e["payload"] for e in received if e["type"] == "avatar.behavior"]
                    if features is None:
                        assert not contexts
                        continue
                    assert {"activity": "conversation", "emotion": "happy", "intensity": 0.75,
                            "attention": "user", "gesture_intensity": 0.5} in contexts
                    assert contexts[-1]["activity"] == "idle"
                    snapshot = {"type": "avatar.behavior", "payload": contexts[-1]}
                    for invalid in ({"intensity": -1}, {"gesture_intensity": 1.1}, {"attention": [1, 2]},
                                    {"activity": "shell"}, {"joints": [1, 2, 3]}, {"emotion": 2}):
                        with pytest.raises(ValueError):
                            validate_event({**snapshot, "payload": {**contexts[-1], **invalid}})
                    await peer.send(encode_message(snapshot))
                    assert (await receive(peer))["type"] == "error"

    asyncio.run(exercise())
