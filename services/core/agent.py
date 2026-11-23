"""Run Angela's authenticated loopback service for the Godot desktop client."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import suppress
import hmac
import logging
import os
import signal

from .adapters.desktop import DesktopChat, create_desktop_runtime
from .event_bus import EventBus, MAX_FRAME_BYTES, decode_event, encode_event
from .state_manager import StateManager

HOST = "127.0.0.1"
DEFAULT_PORT = 41321
logger = logging.getLogger(__name__)


def create_gateway():
    from services.tool_gateway.server import GatewaySession

    return GatewaySession()


class DesktopSession:
    """Keep one client's tool grants, chat task and outgoing avatar events together."""

    def __init__(self, chat: DesktopChat, gateway, bus: EventBus) -> None:
        self.chat = chat
        self.gateway = gateway
        self.bus = bus
        self.state = StateManager(bus)
        self.turn: asyncio.Task | None = None

    async def handle(self, event: dict) -> None:
        kind, payload = event["type"], event["payload"]
        if kind == "chat.send":
            if self.turn is not None and not self.turn.done():
                await self.bus.publish("error", message="請等候當前回覆完成。")
            elif not payload["text"].strip():
                await self.bus.publish("error", message="請輸入訊息。")
            else:
                self.turn = asyncio.create_task(self._chat(payload["text"]))
            return
        try:
            if kind == "tool.request":
                response = self.gateway.request(payload["name"])
            elif kind == "tool.approval":
                response = await asyncio.to_thread(self.gateway.decide, payload["request_id"], payload["approved"])
            else:
                await self.bus.publish("error", message="此事件無法由客戶端發送。")
                return
        except ValueError:
            await self.bus.publish("error", message="工具請求無效或已過期。")
            return
        except OSError:
            await self.bus.publish("error", message="工具服務暫時無法使用。")
            return
        await self.bus.publish(response["type"], **response["payload"])

    async def _chat(self, text: str) -> None:
        try:
            await self.chat.handle(text, self.bus, self.state)
        except Exception:
            # Provider exception text can include request metadata or credentials.
            with suppress(ConnectionError, asyncio.TimeoutError):
                await self.bus.publish("error", message="對話服務暫時無法回應，請檢查模型設定。")

    async def close(self) -> None:
        try:
            self.gateway.close()
        finally:
            if self.turn is not None:
                self.turn.cancel()
                await asyncio.gather(self.turn, return_exceptions=True)


class DesktopAgent:
    def __init__(self, token: str, *, runtime_factory=create_desktop_runtime, gateway_factory=create_gateway) -> None:
        if not token.strip() or len(token) > 512:
            raise ValueError("ANGELA_DESKTOP_TOKEN must be a non-empty token of at most 512 characters")
        self._token = token.encode("utf-8")
        self._chat = DesktopChat(runtime_factory)
        self._gateway_factory = gateway_factory
        self._server: asyncio.Server | None = None
        self._clients: dict[asyncio.Task, asyncio.StreamWriter] = {}
        self._closing = False

    async def start(self, port: int = DEFAULT_PORT) -> int:
        if self._server is not None:
            raise RuntimeError("Desktop server is already running")
        self._closing = False
        self._server = await asyncio.start_server(self._connected, HOST, port, limit=MAX_FRAME_BYTES)
        return self._server.sockets[0].getsockname()[1]

    def _connected(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._closing:
            writer.close()
            return
        task = asyncio.create_task(self._serve_client(reader, writer))
        self._clients[task] = writer
        task.add_done_callback(self._clients.pop)

    async def _serve_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        session = None
        bus = EventBus()

        async def send(event: dict) -> None:
            writer.write(encode_event(event))
            await asyncio.wait_for(writer.drain(), timeout=10)

        bus.subscribe(send)
        try:
            first = decode_event(await asyncio.wait_for(reader.readuntil(b"\n"), timeout=5))
            if first["type"] != "session.hello" or not hmac.compare_digest(
                first["payload"]["token"].encode("utf-8"), self._token
            ):
                await bus.publish("error", message="桌面驗證失敗。")
                return
            session = DesktopSession(self._chat, self._gateway_factory(), bus)
            await bus.publish("session.ready")
            while True:
                event = decode_event(await reader.readuntil(b"\n"))
                await session.handle(event)
        except (asyncio.IncompleteReadError, ConnectionError, asyncio.TimeoutError):
            pass
        except (asyncio.LimitOverrunError, ValueError, RecursionError):
            with suppress(ConnectionError, asyncio.TimeoutError):
                await bus.publish("error", message="無效的桌面事件。")
        except Exception as error:
            logger.error("Desktop session failed (%s)", type(error).__name__)
            with suppress(ConnectionError, asyncio.TimeoutError):
                await bus.publish("error", message="桌面服務暫時無法使用。")
        finally:
            writer.close()
            if session is not None:
                try:
                    await session.close()
                except Exception as error:
                    logger.error("Desktop session cleanup failed (%s)", type(error).__name__)
            with suppress(ConnectionError):
                await writer.wait_closed()

    async def close(self) -> None:
        self._closing = True
        if self._server is not None:
            self._server.close()
        clients = dict(self._clients)
        for client, writer in clients.items():
            writer.close()
            client.cancel()
        await asyncio.gather(*clients, return_exceptions=True)
        if self._server is not None:
            await self._server.wait_closed()
            self._server = None
        await self._chat.close()


async def serve(token: str, port: int) -> None:
    agent = DesktopAgent(token)
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed = False
    try:
        with suppress(NotImplementedError):
            loop.add_signal_handler(signal.SIGTERM, stopped.set)
            installed = True
        bound = await agent.start(port)
        print(f"Angela desktop service listening on {HOST}:{bound}", flush=True)
        await stopped.wait()
    finally:
        try:
            await agent.close()
        finally:
            if installed:
                loop.remove_signal_handler(signal.SIGTERM)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", default=os.environ.get("ANGELA_DESKTOP_PORT", DEFAULT_PORT), type=int)
    options = parser.parse_args(argv)
    if not 0 <= options.port <= 65535:
        parser.error("port must be in 0..65535")
    try:
        asyncio.run(serve(os.environ.get("ANGELA_DESKTOP_TOKEN", ""), options.port))
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
