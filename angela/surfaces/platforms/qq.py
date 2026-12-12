from __future__ import annotations

import asyncio
import os
from contextlib import AsyncExitStack
from typing import Any

from ._support import (
    AdapterRuntime,
    DebouncedDispatcher,
    PlatformIdentity,
    load_environment,
    require_access_policy,
    setup_logger,
    split_message,
    whitelist_values,
)

logger = setup_logger(__name__)

try:
    import httpx
    from qqbot_agent_sdk import EventParser, WSCallbacks
    from qqbot_agent_sdk import QQApiClient as _SDKQQApiClient
    from qqbot_agent_sdk import QQWebSocket as _SDKQQWebSocket
    from qqbot_agent_sdk.constants import MAX_MESSAGE_LENGTH
    from qqbot_agent_sdk.dto import MessageToCreate

    _QQ_AVAILABLE = True

    QQWebSocket = _SDKQQWebSocket

    class QQApiClient(_SDKQQApiClient):
        @staticmethod
        def build_text_body(
            content: str, reply_to: str | None = None, markdown: bool = True,
            max_length: int = MAX_MESSAGE_LENGTH,
        ) -> MessageToCreate:
            body = _SDKQQApiClient.build_text_body(content, reply_to, markdown, max_length)
            # Keep the passive-reply msg_id. A visible quote would reproduce
            # the sender's unreviewed words beside the approved outgoing text.
            body.message_reference = None
            return body

except ModuleNotFoundError:  # Identity/policy helpers remain importable in tests.
    httpx = Any  # type: ignore[assignment]
    EventParser = QQApiClient = QQWebSocket = WSCallbacks = Any  # type: ignore[assignment,misc]
    _QQ_AVAILABLE = False


def _csv_env(name: str) -> set[str]:
    return {item.strip() for item in os.getenv(name, "").split(",") if item.strip()}


def qq_identity(user_id: str, chat_scope: str, display_name: str = "") -> PlatformIdentity:
    """QQ openids are scene-scoped, so retain the scene in the memory key."""

    opaque_id = user_id.strip()
    scope = chat_scope.strip().casefold()
    stable_id = f"{scope}:{opaque_id}"
    return PlatformIdentity("qq", stable_id, display_name.strip() or opaque_id)


class QQAdapter:
    """QQ official-bot event parser and REST sender."""

    def __init__(
        self, api: Any, runtime: AdapterRuntime, parser: Any | None = None, *,
        app_id: str = "",
    ):
        self.api = api
        self.app_id = app_id or getattr(api, "app_id", "")
        self.runtime = runtime
        self.parser = parser or EventParser()
        self.dispatcher = DebouncedDispatcher(runtime)
        self.allowed_users = whitelist_values("qq", "QQ_ALLOWED_USERS")
        self.allowed_chats = whitelist_values("qq", "QQ_ALLOWED_CHATS")
        self.allowed_scopes = _csv_env("QQ_ALLOWED_SCOPES") or {"c2c", "dm"}

    async def _send_text(self, event: Any, text: str) -> None:
        reply_to = str(event.message_id or "").strip()
        if not reply_to:
            raise ValueError("QQ passive delivery requires the incoming message ID")
        limit = int(os.getenv("QQ_MESSAGE_LIMIT", "4000"))
        for chunk in split_message(text, limit):
            await self.api.send_text(
                str(event.chat_scope),
                str(event.chat_id),
                chunk,
                reply_to=reply_to,
                markdown=False,
                max_length=limit,
            )

    async def _set_typing(self, event: Any, active: bool) -> None:
        if active and str(event.chat_scope).casefold() == "c2c":
            await self.api.send_typing(str(event.chat_id), str(event.message_id))

    async def on_message_event(self, event_type: str, raw: dict[str, Any]) -> None:
        """Parse and enqueue only; returning quickly releases the WS callback."""

        event = self.parser.parse(event_type, raw)
        if not event or event.chat_scope not in {"c2c", "dm"} or event.chat_scope not in self.allowed_scopes:
            return
        if not event.message_id or not event.user_id or not event.chat_id or not str(event.content or "").strip():
            return
        if self.allowed_users and str(event.user_id) not in self.allowed_users:
            return
        if self.allowed_chats and str(event.chat_id) not in self.allowed_chats:
            return
        identity = qq_identity(
            str(event.user_id),
            str(event.chat_scope),
            str(getattr(event, "user_name", "") or ""),
        )
        self.dispatcher.submit(
            conversation_key=f"{event.chat_scope}:{event.chat_id}:{identity.key}",
            identity=identity,
            text=str(event.content).strip(),
            send_text=lambda value: self._send_text(event, value),
            set_typing=lambda active: self._set_typing(event, active),
            event_id=str(event.message_id or "") or None,
            event_scope=str(self.app_id or event.chat_scope),
        )

    async def close(self) -> None:
        await self.dispatcher.close()


class _QQGatewayState:
    """Small state holder satisfying the official WSCallbacks contract."""

    def __init__(self) -> None:
        self.session_id: str | None = None
        self.last_seq: int | None = None
        self.heartbeat_interval = 0.0
        self.loop = asyncio.get_running_loop()
        self.status: asyncio.Queue[str | None] = asyncio.Queue()

    def get_session(self) -> tuple[str | None, int | None]:
        return self.session_id, self.last_seq

    def set_session(self, session_id: str | None, last_seq: int | None) -> None:
        self.session_id, self.last_seq = session_id, last_seq

    def set_heartbeat_interval(self, seconds: float) -> None:
        self.heartbeat_interval = seconds

    def connected(self) -> None:
        # The SDK calls this only after a READY or RESUMED dispatch.
        logger.info("QQ gateway READY/RESUMED")
        self.loop.call_soon_threadsafe(self.status.put_nowait, None)

    @staticmethod
    def disconnected() -> None:
        logger.warning("QQ Bot WebSocket 已断开，SDK 将尝试恢复会话")

    def fatal_error(self, code: str, message: str) -> None:
        self.loop.call_soon_threadsafe(self.status.put_nowait, code)

    async def wait(self, ready_timeout: float = 60) -> None:
        try:
            failure = await asyncio.wait_for(self.status.get(), ready_timeout)
        except TimeoutError:
            raise RuntimeError("QQ gateway did not reach READY within the startup timeout") from None
        while failure is None:
            failure = await self.status.get()
        raise RuntimeError(f"QQ gateway stopped ({failure})")

    @staticmethod
    def fail_pending(reason: str) -> None:
        logger.warning("QQ Bot 待处理网关请求已失败：%s", reason)


def build_qq_callbacks(
    adapter: QQAdapter, api: Any, state: _QQGatewayState | None = None,
) -> Any:
    state = state or _QQGatewayState()
    callbacks = WSCallbacks(
        on_message_event=adapter.on_message_event,
        on_connected=state.connected,
        on_disconnected=state.disconnected,
        on_fatal_error=state.fatal_error,
        get_token=api.ensure_token_sync,
        get_session=state.get_session,
        set_session=state.set_session,
        set_heartbeat_interval=state.set_heartbeat_interval,
        clear_token=api.clear_token,
        fail_pending=state.fail_pending,
        get_gateway_url=api.get_gateway_url_sync,
    )
    callbacks._adapter_state = state
    return callbacks


async def start_qq_adapter(runtime: AdapterRuntime | None = None) -> None:
    if not _QQ_AVAILABLE:
        raise RuntimeError("请先安装官方依赖：pip install qqbot-agent-sdk")
    if runtime is None:
        load_environment()
    app_id = os.getenv("QQ_APP_ID", "").strip()
    client_secret = os.getenv("QQ_CLIENT_SECRET", "").strip()
    if not app_id or not client_secret:
        raise RuntimeError("QQ_APP_ID and QQ_CLIENT_SECRET are required")
    require_access_policy("qq", "QQ_ALLOWED_USERS", "QQ_ALLOWED_CHATS")

    async with AsyncExitStack() as cleanup:
        if runtime is None:
            runtime = await AdapterRuntime.create()
            cleanup.push_async_callback(runtime.close)
        http_client = await cleanup.enter_async_context(httpx.AsyncClient())
        api = QQApiClient(app_id=app_id, client_secret=client_secret)
        api.setup(http_client)
        adapter = QQAdapter(api, runtime, app_id=app_id)
        cleanup.push_async_callback(adapter.close)
        state = _QQGatewayState()
        ws = QQWebSocket(callbacks=build_qq_callbacks(adapter, api, state))
        await api.ensure_token()
        gateway_url = await api.get_gateway_url()
        ws.start(gateway_url, asyncio.get_running_loop())
        cleanup.push_async_callback(ws.async_stop)
        await state.wait()
