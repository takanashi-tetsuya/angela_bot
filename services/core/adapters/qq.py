from __future__ import annotations

import asyncio
from collections import OrderedDict
from contextlib import AsyncExitStack
import os
from typing import Any

from services.core.chatbot.settings import load_environment

from services.core.chatbot.adapter_support import (
    AdapterRuntime,
    DebouncedDispatcher,
    require_access_policy,
    split_message,
    whitelist_values,
)
from services.core.chatbot.initiative import GroupAttention
from services.core.chatbot.sensitive_topic_filter import SENSITIVE_TOPIC_REPLY
from packages.protocol.contracts.identity import PlatformIdentity
from services.core.chatbot.utils.logger import setup_logger


logger = setup_logger(__name__)

try:
    import httpx
    from qqbot_agent_sdk import EventParser, QQApiClient as _SDKQQApiClient, QQWebSocket as _SDKQQWebSocket, WSCallbacks
    from qqbot_agent_sdk.constants import MAX_MESSAGE_LENGTH
    from qqbot_agent_sdk.dto import MessageToCreate

    _QQ_AVAILABLE = True

    class QQWebSocket(_SDKQQWebSocket):
        def _handle_dispatch(self, event_type: str, data: dict[str, Any]) -> None:
            if event_type != "GROUP_MESSAGE_CREATE":
                return super()._handle_dispatch(event_type, data)
            # SDK 1.2 omits the authorized full-group event from its dispatch table.
            msg_id = data.get("id") if isinstance(data, dict) else None
            if isinstance(msg_id, str) and msg_id and not self._is_duplicate(msg_id):
                self._dispatch_to_main(self._cb.on_message_event(event_type, data))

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


def qq_message_allows(
    *, chat_scope: str, event_type: str, group_mode: str, addressed: bool = False,
) -> bool:
    mode = group_mode.strip().casefold()
    if mode not in {"mentions", "attention", "all", "disabled"}:
        raise ValueError("QQ_GROUP_MODE must be mentions, attention, all, or disabled")
    scope = chat_scope.strip().casefold()
    if scope in {"c2c", "dm"}:
        return True
    if mode == "all":
        return True
    if mode == "disabled":
        return False
    return "_AT_MESSAGE_CREATE" in event_type.upper() or (scope == "group" and addressed)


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
        self.sent_group_refs: OrderedDict[tuple[str, str], None] = OrderedDict()
        self.group_attention = GroupAttention()
        self.latest_direct: OrderedDict[str, tuple[str, str]] = OrderedDict()
        self.group_mode = os.getenv("QQ_GROUP_MODE", "mentions").casefold()
        qq_message_allows(
            chat_scope="c2c", event_type="C2C_MESSAGE_CREATE", group_mode=self.group_mode
        )
        self.allowed_users = whitelist_values("qq", "QQ_ALLOWED_USERS")
        self.allowed_chats = whitelist_values("qq", "QQ_ALLOWED_CHATS")
        self.allowed_scopes = _csv_env("QQ_ALLOWED_SCOPES") or {
            "c2c",
            "group",
            "guild",
        }

    def _group_turn(self, event: Any) -> str | None:
        scope = str(event.chat_scope).casefold()
        user_id = str(event.user_id or "")
        chat_id = str(event.chat_id or "")
        if not user_id or not chat_id or scope not in self.allowed_scopes:
            return None
        if self.allowed_users and user_id not in self.allowed_users:
            return None
        if self.allowed_chats and chat_id not in self.allowed_chats:
            return None
        target = self._full_event_target(event)
        if scope == "group" and self.group_mode == "attention":
            previous = self.latest_direct.pop(chat_id, None)
            if previous and (previous[0] != user_id or target == "other"):
                self.group_attention.relinquish(chat_id, previous[0])
            if event.event_type == "GROUP_AT_MESSAGE_CREATE" or target == "self":
                self.group_attention.relinquish(chat_id, user_id)
                self.latest_direct[chat_id] = (user_id, event.message_id)
                if len(self.latest_direct) > 512:
                    self.latest_direct.popitem(last=False)
                return "direct"
            if target == "other":
                self.group_attention.relinquish(chat_id, user_id)
                return None
            if self.group_attention.followup(chat_id, user_id, event.content):
                return "followup"
            return None
        accepted = qq_message_allows(chat_scope=scope, event_type=str(event.event_type),
                                     group_mode=self.group_mode, addressed=target == "self")
        return "normal" if accepted else None

    def _full_event_target(self, event: Any) -> str | None:
        if event.event_type != "GROUP_MESSAGE_CREATE":
            return None
        raw = event.raw
        mentions = raw.get("mentions")
        if isinstance(mentions, list) and any(
            isinstance(mention, dict) and mention.get("is_you") is True for mention in mentions
        ):
            return "self"
        scene = raw.get("message_scene")
        ext = scene.get("ext") if isinstance(scene, dict) else None
        if not isinstance(ext, list):
            ext = []
        refs = [entry.removeprefix("ref_msg_idx=") for entry in ext
                if isinstance(entry, str) and entry.startswith("ref_msg_idx=")]
        if any((event.chat_id, ref) in self.sent_group_refs for ref in refs):
            return "self"
        return "other" if mentions or refs or event.message_type == 103 else None

    async def _send_text(self, event: Any, text: str) -> None:
        reply_to = str(event.message_id or "").strip()
        if not reply_to:
            raise ValueError("QQ passive delivery requires the incoming message ID")
        limit = int(os.getenv("QQ_MESSAGE_LIMIT", "4000"))
        for chunk in split_message(text, limit):
            receipt = await self.api.send_text(
                str(event.chat_scope),
                str(event.chat_id),
                chunk,
                reply_to=reply_to,
                markdown=False,
                max_length=limit,
            )
            if event.chat_scope == "group" and isinstance(receipt, dict):
                info = receipt.get("ext_info")
                ref = info.get("ref_idx") if isinstance(info, dict) else None
                if isinstance(ref, str) and ref:
                    key = (event.chat_id, ref)
                    self.sent_group_refs[key] = None
                    self.sent_group_refs.move_to_end(key)
                    if len(self.sent_group_refs) > 512:
                        self.sent_group_refs.popitem(last=False)

    async def _set_typing(self, event: Any, active: bool) -> None:
        if active and str(event.chat_scope).casefold() == "c2c":
            await self.api.send_typing(str(event.chat_id), str(event.message_id))

    async def on_message_event(self, event_type: str, raw: dict[str, Any]) -> None:
        """Parse and enqueue only; returning quickly releases the WS callback."""

        if event_type in {"GROUP_MESSAGE_CREATE", "GROUP_AT_MESSAGE_CREATE"} and isinstance(raw, dict):
            author = raw.get("author")
            if isinstance(author, dict) and author.get("bot") is True:
                return
        if event_type == "GROUP_MESSAGE_CREATE":
            if not isinstance(raw, dict) or not isinstance(raw.get("id"), str) or not raw["id"]:
                return
            # The two official event schemas share group identity fields. Keep the
            # original full-mode text (including any mentions of other members).
            event = self.parser.parse("GROUP_AT_MESSAGE_CREATE", raw)
            if event is not None:
                event.event_type = event_type
                event.content = raw.get("content") if isinstance(raw.get("content"), str) else ""
        else:
            event = self.parser.parse(event_type, raw)
        if (event is None or not str(event.message_id or "").strip()
                or not str(event.content or "").strip()):
            return
        decision = self._group_turn(event)
        if decision is None:
            return
        identity = qq_identity(
            str(event.user_id),
            str(event.chat_scope),
            str(getattr(event, "user_name", "") or ""),
        )
        # The runtime may split a response into paragraphs. Open the window
        # only after all sends succeed and the runtime confirms completion.
        sent_answer = False

        async def send(value):
            nonlocal sent_answer
            await self._send_text(event, value)
            sent_answer = value.strip() != SENSITIVE_TOPIC_REPLY

        def delivered():
            if (decision == "direct" and sent_answer and not event.content.lstrip().startswith("/")
                    and self.latest_direct.get(event.chat_id) == (event.user_id, event.message_id)):
                self.group_attention.answered(event.chat_id, event.user_id)

        self.dispatcher.submit(
            conversation_key=f"{event.chat_scope}:{event.chat_id}:{identity.key}",
            identity=identity,
            text=str(event.content).strip(),
            send_text=send,
            set_typing=lambda active: self._set_typing(event, active),
            event_id=str(event.message_id or "") or None,
            event_scope=str(self.app_id or event.chat_scope),
            **({"on_delivered": delivered} if decision in {"direct", "followup"} else {}),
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
    setattr(callbacks, "_adapter_state", state)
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


if __name__ == "__main__":
    asyncio.run(start_qq_adapter())
