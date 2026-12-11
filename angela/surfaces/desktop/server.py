"""The local WebSocket the Godot desktop body connects to.

Every message is one JSON object {"type": ..., "payload": {...}}. The client
authenticates with session.hello{token}; the server answers session.ready{}.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
from typing import Any

from websockets.asyncio.server import Server, ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from angela.conversation.assistant import Assistant
from angela.domain import Action, Identity, Inbound, Reply
from angela.sandbox.approvals import Approval

log = logging.getLogger(__name__)

MAX_MESSAGE_BYTES = 512 * 1024
HANDSHAKE_SECONDS = 5
IDENTITY = Identity("desktop", "owner", "owner")


def event(kind: str, payload: dict[str, Any] | None = None) -> str:
    return json.dumps({"type": kind, "payload": payload or {}}, ensure_ascii=False)


class DesktopChannel:
    platform = "desktop"

    def __init__(self, server: DesktopServer) -> None:
        self.server = server

    async def send(self, text: str) -> None:
        if not await self.server.broadcast("chat.reply", {"text": text}):
            raise ConnectionError("the desktop is not connected")

    async def typing(self, active: bool) -> None:
        await self.server.broadcast("avatar.state", {"state": "thinking" if active else "idle"})

    async def present(self, reply: Reply) -> None:
        await self.server.broadcast("avatar.emotion", {"emotion": reply.emotion.value})
        if reply.action is not Action.SPEAK:
            await self.server.broadcast("avatar.action", {"action": reply.action.value})


class DesktopServer:
    def __init__(self, assistant: Assistant, token: str, host: str = "127.0.0.1", port: int = 0) -> None:
        self.assistant = assistant
        self.token = token
        self.host = host
        self.port = port
        self.clients: set[ServerConnection] = set()
        self.channel = DesktopChannel(self)
        self._server: Server | None = None
        self._turns: set[asyncio.Task] = set()

    async def start(self) -> int:
        self._server = await serve(self._session, self.host, self.port, max_size=MAX_MESSAGE_BYTES)
        self.port = self._server.sockets[0].getsockname()[1] if self._server.sockets else self.port
        sandbox = self.assistant.s.sandbox
        if sandbox is not None:
            sandbox.listeners.append(self.on_approval)
        return self.port

    async def close(self) -> None:
        self.assistant.s.notifier.unregister_push("desktop")
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def broadcast(self, kind: str, payload: dict[str, Any]) -> bool:
        message = event(kind, payload)
        delivered = False
        for client in list(self.clients):
            try:
                await client.send(message)
                delivered = True
            except ConnectionClosed:
                self.clients.discard(client)
        return delivered

    async def push(self, reply: Reply) -> None:
        await self.channel.present(reply)
        await self.channel.send(reply.text)

    async def on_approval(self, approval: Approval) -> None:
        argv = ([approval.arguments.get("command", "")] if approval.tool == "run_command"
                else [approval.arguments.get("path", ""), approval.arguments.get("content", "")[:2000]])
        await self.broadcast("tool.approval_requested", {
            "request_id": approval.id, "name": approval.tool, "argv": [str(a) for a in argv],
            "level": approval.review.split(" ", 1)[0]})

    async def _session(self, websocket: ServerConnection) -> None:
        try:
            first = await asyncio.wait_for(websocket.recv(), HANDSHAKE_SECONDS)
            kind, payload = _parse(first)
            if kind != "session.hello" or not hmac.compare_digest(str(payload.get("token", "")), self.token):
                await websocket.close(1008, "authentication failed")
                return
        except (TimeoutError, ValueError, ConnectionClosed):
            await websocket.close(1008, "authentication failed")
            return
        await websocket.send(event("session.ready"))
        self.clients.add(websocket)
        self.assistant.s.notifier.register_push("desktop", self.push)
        try:
            async for raw in websocket:
                try:
                    kind, payload = _parse(raw)
                except ValueError:
                    await websocket.send(event("error", {"message": "無效的訊息"}))
                    continue
                await self._on_event(websocket, kind, payload)
        except ConnectionClosed:
            pass
        finally:
            self.clients.discard(websocket)
            if not self.clients:
                self.assistant.s.notifier.unregister_push("desktop")

    async def _on_event(self, websocket: ServerConnection, kind: str, payload: dict[str, Any]) -> None:
        if kind == "chat.send":
            text = str(payload.get("text") or "").strip()
            if text:
                task = asyncio.create_task(self._turn(text))
                self._turns.add(task)
                task.add_done_callback(self._turns.discard)
        elif kind == "tool.approval":
            request_id = str(payload.get("request_id") or "")
            decided = await self.assistant.decide_approval(request_id, payload.get("approved") is True)
            if decided is None:
                await websocket.send(event("error", {"message": "這個確認已經處理過或已過期。"}))
                return
            approval, outcome = decided
            await self.broadcast("tool.result", {"status": outcome.status, "output": outcome.output[:4000],
                                                 "level": approval.review.split(" ", 1)[0],
                                                 **({"exit_code": outcome.exit_code}
                                                    if outcome.exit_code is not None else {})})
        else:
            await websocket.send(event("error", {"message": f"此版本不支援 {kind}"}))

    async def _turn(self, text: str) -> None:
        try:
            await self.assistant.handle(Inbound(IDENTITY, text), self.channel)
        except Exception:  # noqa: BLE001
            log.exception("desktop turn failed")
            await self.broadcast("avatar.state", {"state": "idle"})


def _parse(raw: str | bytes) -> tuple[str, dict[str, Any]]:
    if isinstance(raw, bytes):
        raise ValueError("binary frames are not supported")
    packet = json.loads(raw)
    if (not isinstance(packet, dict) or set(packet) != {"type", "payload"}
            or not isinstance(packet["type"], str) or not isinstance(packet["payload"], dict)):
        raise ValueError("bad packet")
    return packet["type"], packet["payload"]
