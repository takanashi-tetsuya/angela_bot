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
from websockets.exceptions import ConnectionClosed

from .desktop_transport import DEFAULT_PORT, HOST, DesktopListener, Receive, Send, Transport
from .event_bus import EventBus
from .state_manager import StateManager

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
                await self.bus.publish("tool.request", name=payload["name"])
            elif kind == "tool.approval":
                async with self.state.running_tool(payload["approved"]):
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
            with suppress(ConnectionError, ConnectionClosed, asyncio.TimeoutError):
                await self.bus.publish("error", message="對話服務暫時無法回應，請檢查模型設定。")

    async def close(self) -> None:
        try:
            self.gateway.close()
        finally:
            if self.turn is not None:
                self.turn.cancel()
                await asyncio.gather(self.turn, return_exceptions=True)


class DesktopAgent:
    def __init__(self, token: str, *, runtime_factory=create_desktop_runtime, gateway_factory=create_gateway,
                 mock: bool = False, transport: Transport = "websocket") -> None:
        if not token.strip() or len(token) > 512:
            raise ValueError("ANGELA_DESKTOP_TOKEN must be a non-empty token of at most 512 characters")
        if mock:
            from .adapters.desktop_mock import create_mock_runtime
            runtime_factory = create_mock_runtime
        self._token = token.encode("utf-8")
        self._chat = DesktopChat(runtime_factory)
        self._gateway_factory = gateway_factory
        self._listener = DesktopListener(self._serve_client, transport)

    async def start(self, port: int = DEFAULT_PORT) -> int:
        return await self._listener.start(port)

    async def _serve_client(self, receive: Receive, send: Send) -> None:
        session = None
        bus = EventBus()

        async def deliver(event: dict) -> None:
            await asyncio.wait_for(send(event), timeout=10)

        bus.subscribe(deliver)
        try:
            first = await asyncio.wait_for(receive(), timeout=5)
            if first["type"] != "session.hello" or not hmac.compare_digest(
                first["payload"]["token"].encode("utf-8"), self._token
            ):
                await bus.publish("error", message="桌面驗證失敗。")
                return
            session = DesktopSession(self._chat, self._gateway_factory(), bus)
            await bus.publish("session.ready")
            while True:
                event = await receive()
                await session.handle(event)
        except (asyncio.IncompleteReadError, ConnectionError, ConnectionClosed, asyncio.TimeoutError):
            pass
        except (asyncio.LimitOverrunError, ValueError, RecursionError):
            with suppress(ConnectionError, ConnectionClosed, asyncio.TimeoutError):
                await bus.publish("error", message="無效的桌面事件。")
        except Exception as error:
            logger.error("Desktop session failed (%s)", type(error).__name__)
            with suppress(ConnectionError, ConnectionClosed, asyncio.TimeoutError):
                await bus.publish("error", message="桌面服務暫時無法使用。")
        finally:
            if session is not None:
                try:
                    await session.close()
                except Exception as error:
                    logger.error("Desktop session cleanup failed (%s)", type(error).__name__)

    async def close(self) -> None:
        await self._listener.close()
        await self._chat.close()


async def serve(token: str, port: int, *, mock: bool = False, transport: Transport = "websocket") -> None:
    agent = DesktopAgent(token, mock=mock, transport=transport)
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
    parser.add_argument("--mock", action="store_true", help="use the local demonstration chatbot")
    parser.add_argument("--transport", choices=("websocket", "jsonl"), default="websocket")
    options = parser.parse_args(argv)
    if not 0 <= options.port <= 65535:
        parser.error("port must be in 0..65535")
    try:
        asyncio.run(serve(os.environ.get("ANGELA_DESKTOP_TOKEN", ""), options.port,
                          mock=options.mock, transport=options.transport))
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
