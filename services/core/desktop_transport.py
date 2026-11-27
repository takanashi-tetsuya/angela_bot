"""Loopback WebSocket transport and the explicit 0.0.1 JSON Lines compatibility mode."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from http import HTTPStatus
from typing import Literal

from websockets.asyncio.server import Server, ServerConnection, serve

from .event_bus import Event, MAX_FRAME_BYTES, decode_event, decode_message, encode_event, encode_message

HOST = "127.0.0.1"
DEFAULT_PORT = 41321
Transport = Literal["websocket", "jsonl"]
Receive = Callable[[], Awaitable[Event]]
Send = Callable[[Event], Awaitable[None]]
Handler = Callable[[Receive, Send], Awaitable[None]]


class DesktopListener:
    def __init__(self, handler: Handler, transport: Transport, *, experimental_microphone=False):
        if transport not in ("websocket", "jsonl"):
            raise ValueError("Unknown desktop transport")
        self._handler = handler
        self._transport = transport
        self._experimental_microphone = experimental_microphone
        self.mind_available = False
        self._server: asyncio.Server | Server | None = None
        self._clients: set[asyncio.Task] = set()

    async def start(self, port: int) -> int:
        if self._server is not None:
            raise RuntimeError("Desktop server is already running")
        if self._transport == "websocket":
            self._server = await serve(
                self._websocket, HOST, port, origins=[None], process_request=_local_endpoint,
                compression=None, open_timeout=5, close_timeout=1, max_size=MAX_FRAME_BYTES,
                max_queue=16, server_header=None,
            )
        else:
            self._server = await asyncio.start_server(self._json_lines, HOST, port, limit=MAX_FRAME_BYTES)
        return self._server.sockets[0].getsockname()[1]

    async def _session(self, receive: Receive, send: Send) -> None:
        if self._server is None:
            return
        task = asyncio.current_task()
        self._clients.add(task)
        try:
            await self._handler(receive, send)
        finally:
            self._clients.discard(task)

    async def _websocket(self, peer: ServerConnection) -> None:
        features = {part.strip() for header in peer.request.headers.get_all("X-Angela-Features")
                    for part in header.split(",")}
        async def receive() -> Event:
            event = decode_message(await peer.recv())
            if event["type"].startswith("mind.") and ("mind.board.v1" not in features or not self.mind_available):
                raise ValueError("Mind board capability was not negotiated")
            if event["type"].startswith("autonomy.") and "autonomy.v1" not in features:
                raise ValueError("Autonomy capability was not negotiated")
            if event["type"] == "autonomy.speech.status.request" and "autonomy.speech-status.v1" not in features:
                raise ValueError("Speech status capability was not negotiated")
            return event

        async def send(event: Event) -> None:
            if event["type"] != "avatar.behavior" or "avatar.behavior" in features:
                if "speech.performance" not in features:
                    event = _legacy_voice(event)
                if event["type"] == "voice.playback.begin" and "voice.segment.v1" not in features:
                    event = {**event, "payload": {k: v for k, v in event["payload"].items() if k != "segment"}}
                await peer.send(encode_message(event))
                if event["type"] == "session.ready" and "autonomy.v1" in features:
                    supported = {"speech_status": True} if "autonomy.speech-status.v1" in features else {}
                    await peer.send(encode_message({"type": "autonomy.supported", "payload": supported}))
                if event["type"] == "session.ready" and self._experimental_microphone and "voice.live.v2" in features:
                    await peer.send(encode_message({"type":"voice.live.supported", "payload":{}}))
                if event["type"] == "session.ready" and self.mind_available and "mind.board.v1" in features:
                    await peer.send(encode_message({"type":"mind.supported", "payload":{}}))

        await self._session(receive, send)

    async def _json_lines(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        async def receive() -> Event:
            event = decode_event(await reader.readuntil(b"\n"))
            if event["type"].startswith(("autonomy.", "mind.")):
                raise ValueError("This capability requires the negotiated WebSocket transport")
            return event

        # The previous client expects one avatar snapshot per chat phase.
        last_snapshot = None

        async def send(event: Event) -> None:
            nonlocal last_snapshot
            kind = event["type"]
            if kind == "avatar.state":
                phase = event["payload"]["state"]
                if phase == "working" or (phase == "idle" and last_snapshot is None):
                    return
                if phase == last_snapshot:
                    return
                last_snapshot = phase
                face, clip = {"thinking": ("thinking", "idle"), "speaking": ("happy", "talk"),
                              "idle": ("neutral", "idle")}[phase]
                event = {"type": kind, "payload": {"expression": face, "animation": clip, "mouth_open": 0.0}}
            elif kind in {"avatar.behavior", "avatar.action", "avatar.emotion", "speech.start", "speech.end", "tool.request"}:
                return
            writer.write(encode_event(_legacy_voice(event)))
            await writer.drain()

        try:
            await self._session(receive, send)
        finally:
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()

    async def close(self) -> None:
        server, self._server = self._server, None
        if server is None:
            return
        server.close()
        clients = tuple(self._clients)
        for task in clients:
            task.cancel()
        await asyncio.gather(*clients, return_exceptions=True)
        await server.wait_closed()


def _legacy_voice(event: Event) -> Event:
    if event["type"] == "voice.playback.begin" and "performance" in event["payload"]:
        return {**event, "payload": {k: v for k, v in event["payload"].items() if k != "performance"}}
    return event


def _local_endpoint(peer, request):
    if request.path != "/":
        return peer.respond(HTTPStatus.NOT_FOUND, "Unknown endpoint\n")
    host, port = peer.local_address[:2]
    if request.headers.get_all("Host") != [f"{host}:{port}"]:
        return peer.respond(HTTPStatus.BAD_REQUEST, "Local endpoint required\n")
    return None
