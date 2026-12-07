"""Run Angela's authenticated loopback service for the Godot desktop client."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import AsyncExitStack, suppress
from functools import partial
import hmac
import fcntl
import logging
import os
import signal
from uuid import uuid4

from .adapters.desktop import DesktopChat, create_desktop_runtime
from .chatbot.call_options import accepts_keyword
from .chatbot.character_life import asks_screen_capability
from websockets.exceptions import ConnectionClosed

from .desktop_tasks import DesktopTasks
from .desktop_voice import DesktopVoice, MICROPHONE_EVENTS
from .desktop_transport import DEFAULT_PORT, HOST, DesktopListener, Receive, Send, Transport
from .event_bus import EventBus
from .mind_board import handle_board
from .screen_dialogue import asks_to_inspect, inspect_activity
from .screen_recall import is_recall_request, recall_activity
from .state_manager import StateManager

logger = logging.getLogger(__name__)


def create_gateway():
    from services.tool_gateway.client import GatewayClient

    return GatewayClient()


class DesktopSession:
    """Keep one client's tool grants, chat task and outgoing avatar events together."""

    def __init__(self, chat: DesktopChat, gateway, bus: EventBus, *, mock=False, motion_surface=None,
                 experimental_microphone=False, mind=None) -> None:
        self.chat = chat
        self.gateway = gateway
        self.bus = bus
        self.state = StateManager(bus)
        self._mock = mock
        self.motion_surface = motion_surface
        self.mind = mind
        self._session_id = uuid4().hex
        self.turn: asyncio.Task | None = None
        self.voice = DesktopVoice(bus, partial(self._submit, voice_turn=True), self._cancel_turn,
                                  experimental_microphone=experimental_microphone)
        self.autonomy = None
        self._renderer_lease = None
        self.tasks = DesktopTasks(bus, chat)
        self._tools = asyncio.Queue(maxsize=8)
        self._tool_worker: asyncio.Task | None = None

    async def _submit(self, text: str, *, allow_tools: bool = False, voice_turn: bool = False) -> None:
        if self.autonomy and self.autonomy.screen.state == "active":
            self.autonomy.exploration.conversation(text)
        if allow_tools and text.strip() and text.strip().split(maxsplit=1)[0] == "/task":
            await self.tasks.submit_command(text)
        elif self.turn is not None and not self.turn.done():
            await self.bus.publish("error", message="今の返事が終わるまで、少し待ってね。")
        elif not text.strip():
            await self.bus.publish("error", message="メッセージを入力してね。")
        elif allow_tools and text.strip().split(maxsplit=1)[0] == "/dev":
            self.turn = asyncio.create_task(self._development(text))
        else:
            self.tasks.message_received()
            self.turn = asyncio.create_task(self._foreground_chat(text, voice_turn=voice_turn))

    async def _foreground_chat(self, text, *, voice_turn):
        if self.mind:
            self.mind.enter_foreground(self._session_id)
        try:
            await self._chat(text, voice_turn=voice_turn)
        finally:
            if self.mind:
                self.mind.leave_foreground(self._session_id)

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
        # An authenticated old renderer can still send these without a feature
        # header. Ignore them before treating an onset as user interaction.
        if kind in MICROPHONE_EVENTS and not self.voice.experimental_microphone:
            return
        if kind in {"mind.board.read", "mind.board.edit"}:
            await handle_board(self.mind, self.bus, kind, payload)
            return
        if kind == "autonomy.ready":
            await self._attach_renderer(payload["actions"])
            if self.autonomy and "skills" in payload:
                await self.autonomy.visual_capabilities(payload["skills"])
            return
        if kind.startswith("autonomy."):
            if self.autonomy and kind in {"autonomy.configure", "autonomy.presence", "autonomy.result",
                                         "autonomy.touch", "autonomy.perception.configure", "autonomy.speech.status.request"}:
                if self.mind and kind == "autonomy.presence":
                    lock = self._session_id + ".ui"
                    if payload["busy"]:
                        self.mind.enter_foreground(lock)
                    else:
                        self.mind.leave_foreground(lock)
                await self.autonomy.control(kind, payload)
            return
        if self.autonomy and kind in {"chat.send", "voice.capture.begin"}:
            await self.autonomy.user_interaction()
        if kind in MICROPHONE_EVENTS or kind in {"voice.configure", "voice.playback.ack", "voice.playback.started"}:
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

    async def _attach_renderer(self, actions) -> None:
        if self.autonomy:
            await self.autonomy.update_capabilities(actions)
            return
        from packages.protocol.contracts.paths import application_home
        from services.autonomy.runtime import DesktopAutonomy

        home = application_home() / "data" / ("autonomy-mock" if self._mock else "autonomy")
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        lease = (home / "renderer.lock").open("a")
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lease.close()
            await self.bus.publish("error", message="自律行動は別のデスクトップに接続しています。")
            return
        self._renderer_lease = lease
        provider = None
        if self._mock:
            from .adapters.desktop_mock import mock_behavior_decision
            provider = mock_behavior_decision
        self.autonomy = DesktopAutonomy(home / "state.sqlite", self.bus, self.voice,
                                        provider=provider, psychology=self.chat.relationship_revision, mind=self.mind)
        self.autonomy.screen.motion_surface = self.motion_surface
        self.autonomy.screen.defer_model = self.voice.prioritizes_conversation
        from services.core.chatbot.persona import load_persona, use_persona
        from services.core.adapters.desktop import desktop_profile
        from services.perception.attention import AttentionTraits
        with use_persona(desktop_profile()):
            self.autonomy.exploration.attention.traits = AttentionTraits.from_profile(load_persona())
        self.bus.subscribe(self.autonomy.observe)
        await self.autonomy.start(actions)
        if self.mind:
            self.mind.renderer = self.autonomy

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

    async def _chat(self, text: str, *, voice_turn=False) -> None:
        try:
            if is_recall_request(text):
                local_reply = partial(recall_activity, self.autonomy, text)
            elif asks_to_inspect(text) and not (self.mind and self.mind.active and asks_screen_capability(text)):
                local_reply = partial(inspect_activity, self.autonomy)
            else:
                local_reply = None
            if local_reply is not None:
                await self.chat.handle(text, self.bus, self.state, local_reply=local_reply)
                return
            options = {}
            if voice_turn and accepts_keyword(self.chat.handle, "voice_turn"):
                options["voice_turn"] = True
            last = self.autonomy.last_spontaneous_speech if self.autonomy else None
            if last and last.get("text") and 0 <= self.autonomy.clock() - last["at"] <= 600:
                options["previous_speech"] = last
            await self.chat.handle(text, self.bus, self.state, **options)
        except Exception:
            # Provider exception text can include request metadata or credentials.
            with suppress(ConnectionError, ConnectionClosed, asyncio.TimeoutError):
                await self.bus.publish("error", message="会話サービスに接続できないわ。モデルの設定を確認してね。")

    async def close(self) -> None:
        # A broken renderer or one failed cleanup must still release this
        # session's speech, pending turn and tool grants. Callbacks run LIFO.
        async with AsyncExitStack() as cleanup:
            if self.mind:
                cleanup.callback(self.mind.leave_foreground, self._session_id + ".ui")
                cleanup.callback(self.mind.leave_foreground, self._session_id)
                if self.autonomy:
                    if self.mind.renderer is self.autonomy:
                        self.mind.renderer = None
            cleanup.push_async_callback(asyncio.to_thread, self.gateway.close)
            if self._tool_worker:
                worker = self._tool_worker
                async def stop_tools():
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)
                cleanup.push_async_callback(stop_tools)
            cleanup.push_async_callback(self._cancel_turn)
            cleanup.push_async_callback(self.voice.close)
            cleanup.push_async_callback(self.tasks.close)
            if self._renderer_lease:
                cleanup.callback(self._renderer_lease.close)
            if self.autonomy:
                cleanup.push_async_callback(self.autonomy.close)


class DesktopAgent:
    def __init__(self, token: str, *, runtime_factory=create_desktop_runtime, gateway_factory=create_gateway,
                 mock: bool = False, transport: Transport = "websocket", experimental_microphone: bool = False,
                 mind_mode: str | None = None, mind_provider=None, local_model=None) -> None:
        if not token.strip() or len(token) > 512:
            raise ValueError("ANGELA_DESKTOP_TOKEN must be a non-empty token of at most 512 characters")
        if mock:
            from .adapters.desktop_mock import create_mock_runtime
            runtime_factory = create_mock_runtime
        self._mock = mock
        self.mind = None
        self._mind_mode = mind_mode or os.environ.get("ANGELA_MIND_MODE", "active")
        self._mind_provider = mind_provider
        self._experimental_microphone = experimental_microphone
        self.motion_surface = None
        self._agent_events = transport == "websocket"
        self._token = token.encode("utf-8")
        self._chat = DesktopChat(runtime_factory, local_model=local_model)
        self._gateway_factory = gateway_factory
        self._listener = DesktopListener(self._serve_client, transport, experimental_microphone=experimental_microphone)

    async def start(self, port: int = DEFAULT_PORT) -> int:
        from packages.protocol.contracts.paths import application_home
        from services.mind.deliberation import quiet_mock_thought
        from services.mind.runtime import MindRuntime

        if self.mind is not None:
            raise RuntimeError("Desktop agent is already running")
        if not self._mock:
            from services.core.chatbot.settings import load_environment
            load_environment()
        home = application_home() / "data" / ("autonomy-mock" if self._mock else "autonomy")
        provider = self._mind_provider or (quiet_mock_thought if self._mock else None)
        mind = MindRuntime(home, mode=self._mind_mode, provider=provider)
        try:
            acquired = await mind.start()
            if not acquired and mind.last_outcome != "legacy":
                raise RuntimeError("Another Core owns this desktop character")
            self.mind = mind
            self._chat.bind_mind(mind)
            await self._chat.recover_character_handoffs()
            self._listener.mind_available = mind.active
            return await self._listener.start(port)
        except BaseException:
            self.mind = None
            await mind.close()
            raise

    async def messaging_runtime(self):
        if self.mind is None:
            raise RuntimeError("Start the personal Core first")
        return await self._chat.messaging_runtime()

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
            session = DesktopSession(self._chat, self._gateway_factory(), bus, mock=self._mock,
                                     motion_surface=self.motion_surface, experimental_microphone=self._experimental_microphone,
                                     mind=self.mind)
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
        async with AsyncExitStack() as cleanup:
            if self.mind:
                cleanup.push_async_callback(self.mind.close)
            cleanup.push_async_callback(self._chat.close)
            cleanup.push_async_callback(self._listener.close)
        self.mind = None


async def serve(token: str, port: int, *, mock: bool = False, transport: Transport = "websocket",
                experimental_microphone: bool = False) -> None:
    agent = DesktopAgent(token, mock=mock, transport=transport, experimental_microphone=experimental_microphone)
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
    parser.add_argument("--experimental-microphone", action="store_true",
                        help="allow the desktop's experimental microphone capture and speech recognition")
    options = parser.parse_args(argv)
    if not 0 <= options.port <= 65535:
        parser.error("port must be in 0..65535")
    try:
        asyncio.run(serve(os.environ.get("ANGELA_DESKTOP_TOKEN", ""), options.port,
                          mock=options.mock, transport=options.transport, experimental_microphone=options.experimental_microphone))
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
