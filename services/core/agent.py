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

from .desktop_tasks import DesktopTasks
from .desktop_voice import DesktopVoice
from .desktop_transport import DEFAULT_PORT, HOST, DesktopListener, Receive, Send, Transport
from .event_bus import EventBus
from .state_manager import StateManager

logger = logging.getLogger(__name__)


def create_gateway():
    from services.tool_gateway.client import GatewayClient

    return GatewayClient()


class DesktopSession:
    """Keep one client's tool grants, chat task and outgoing avatar events together."""

    def __init__(self, chat: DesktopChat, gateway, bus: EventBus, *, mock=False) -> None:
        self.chat = chat
        self.gateway = gateway
        self.bus = bus
        self.state = StateManager(bus)
        self._mock = mock
        self.turn: asyncio.Task | None = None
        self.voice = DesktopVoice(bus, self._submit, self._cancel_turn)
        self.tasks = DesktopTasks(bus, chat)
        self._tools = asyncio.Queue(maxsize=8)
        self._tool_worker: asyncio.Task | None = None

    async def _submit(self, text: str, *, allow_tools: bool = False) -> None:
        if allow_tools and text.strip() and text.strip().split(maxsplit=1)[0] == "/task":
            await self.tasks.submit_command(text)
        elif self.turn is not None and not self.turn.done():
            await self.bus.publish("error", message="請等候當前回覆完成。")
        elif not text.strip():
            await self.bus.publish("error", message="請輸入訊息。")
        elif allow_tools and text.strip().split(maxsplit=1)[0] == "/dev":
            self.turn = asyncio.create_task(self._development(text))
        else:
            self.tasks.message_received()
            self.turn = asyncio.create_task(self._chat(text))

    async def _development(self, text: str) -> None:
        from .desktop_development import plan_development

        await self.state.thinking()
        try:
            proposal = await plan_development(text, mock=self._mock)
        except ValueError:
            await self.bus.publish("error", message="無法將此需求對應到一項授權工具。請說明操作與工作區中的檔名。")
            return
        finally:
            await self.state.finish_turn()
        await self.handle({"type": "tool.request", "payload": proposal})

    async def _cancel_turn(self) -> None:
        if self.turn and self.turn is not asyncio.current_task():
            self.turn.cancel()
            await asyncio.gather(self.turn, return_exceptions=True)

    async def handle(self, event: dict) -> None:
        kind, payload = event["type"], event["payload"]
        if kind in {"voice.configure", "voice.capture.begin", "voice.capture.chunk", "voice.capture.end",
                    "voice.interrupt", "voice.playback.ack"}:
            await self.voice.handle(kind, payload)
        elif kind == "chat.send":
            await self._submit(payload["text"], allow_tools=True)
        elif kind == "agent.approval":
            await self.tasks.decision(payload)
        elif kind == "agent.ack":
            await self.tasks.acknowledge(payload["sequence"])
        elif kind in {"tool.request", "tool.approval"}:
            try:
                self._tools.put_nowait(event)
            except asyncio.QueueFull:
                await self.bus.publish("error", message="工具佇列已滿，請稍後重試。")
                return
            if self._tool_worker is None or self._tool_worker.done():
                self._tool_worker = asyncio.create_task(self._drain_tools())
        else:
            await self.bus.publish("error", message="此事件無法由客戶端發送。")

    async def _drain_tools(self) -> None:
        # Serialize gateway requests without delaying microphone input and playback acknowledgements.
        while not self._tools.empty():
            event = self._tools.get_nowait()
            kind, payload = event["type"], event["payload"]
            try:
                if kind == "tool.request":
                    await self.bus.publish("tool.request", name=payload["name"])
                    args = (payload["arguments"],) if "arguments" in payload else ()
                    async with self.state.running_tool(payload["name"] == "run_tests"):
                        response = await asyncio.to_thread(self.gateway.request, payload["name"], *args)
                else:
                    async with self.state.running_tool(payload["approved"]):
                        response = await asyncio.to_thread(self.gateway.decide, payload["request_id"], payload["approved"])
                await self.bus.publish(response["type"], **response["payload"])
            except ValueError:
                await self.bus.publish("error", message="工具請求不在授權範圍、參數有誤或核准已過期。")
            except OSError:
                await self.bus.publish("error", message="工具服務暫時無法使用。")

    async def _chat(self, text: str) -> None:
        try:
            await self.chat.handle(text, self.bus, self.state)
        except Exception:
            # Provider exception text can include request metadata or credentials.
            with suppress(ConnectionError, ConnectionClosed, asyncio.TimeoutError):
                await self.bus.publish("error", message="對話服務暫時無法回應，請檢查模型設定。")

    async def close(self) -> None:
        await self.tasks.close()
        await self.voice.close()
        await self._cancel_turn()
        if self._tool_worker:
            self._tool_worker.cancel()
            await asyncio.gather(self._tool_worker, return_exceptions=True)
        await asyncio.to_thread(self.gateway.close)


class DesktopAgent:
    def __init__(self, token: str, *, runtime_factory=create_desktop_runtime, gateway_factory=create_gateway,
                 mock: bool = False, transport: Transport = "websocket") -> None:
        if not token.strip() or len(token) > 512:
            raise ValueError("ANGELA_DESKTOP_TOKEN must be a non-empty token of at most 512 characters")
        if mock:
            from .adapters.desktop_mock import create_mock_runtime
            runtime_factory = create_mock_runtime
        self._mock = mock
        self._agent_events = transport == "websocket"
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
            session = DesktopSession(self._chat, self._gateway_factory(), bus, mock=self._mock)
            await bus.publish("session.ready")
            if self._agent_events:
                session.tasks.start()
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
