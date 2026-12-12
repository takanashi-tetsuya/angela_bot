from __future__ import annotations

import os
from contextlib import suppress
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
    from microsoft_teams.api.auth.cloud_environment import (
        from_name as _teams_cloud_from_name,
    )
    from microsoft_teams.apps import App as _TeamsApp

    _TEAMS_AVAILABLE = True
except ModuleNotFoundError:  # Keep Activity policy helpers testable without SDK.
    _TeamsApp = None  # type: ignore[assignment]
    _teams_cloud_from_name = None  # type: ignore[assignment]
    _TEAMS_AVAILABLE = False


def _positive_int_env(name: str, default: str, *, maximum: int | None = None) -> int:
    raw_value = os.getenv(name, default).strip()
    try:
        value = int(raw_value)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if value < 1 or (maximum is not None and value > maximum):
        expected = f"between 1 and {maximum}" if maximum is not None else "positive"
        raise ValueError(f"{name} must be {expected}")
    return value


def _field(value: Any, *names: str, default: Any = None) -> Any:
    """Read one Activity field from SDK models or JSON-shaped test doubles."""

    if value is None:
        return default
    for name in names:
        if isinstance(value, dict) and name in value:
            candidate = value[name]
            if candidate is not None:
                return candidate
            continue
        try:
            candidate = getattr(value, name)
        except (AttributeError, TypeError):
            continue
        if candidate is not None:
            return candidate
    return default


def _sender(activity: Any) -> Any:
    return _field(activity, "from_", "from", default={})


def _tenant_id(activity: Any) -> str:
    channel_data = _field(activity, "channel_data", "channelData", default={})
    tenant = _field(channel_data, "tenant", default={})
    tenant_id = _field(tenant, "id", "tenant_id", "tenantId", default="")
    if tenant_id:
        return str(tenant_id).strip()
    conversation = _field(activity, "conversation", default={})
    return str(
        _field(conversation, "tenant_id", "tenantId", default="") or ""
    ).strip()


def teams_identity(activity: Any) -> PlatformIdentity:
    """Prefer tenant-scoped Entra object ID; fall back to Bot-scoped user ID."""

    sender = _sender(activity)
    aad_object_id = str(
        _field(sender, "aad_object_id", "aadObjectId", default="") or ""
    ).strip()
    bot_scoped_id = str(_field(sender, "id", default="") or "").strip()
    stable_id = aad_object_id or bot_scoped_id
    if not stable_id:
        raise ValueError("Teams Activity has no sender ID")
    tenant_id = _tenant_id(activity)
    platform_user_id = f"{tenant_id}:{stable_id}" if tenant_id else stable_id
    display_name = str(
        _field(sender, "name", "display_name", "displayName", default="")
        or stable_id
    ).strip()
    return PlatformIdentity("teams", platform_user_id, display_name)


def teams_conversation_type(activity: Any) -> str:
    conversation = _field(activity, "conversation", default={})
    raw = str(
        _field(
            conversation,
            "conversation_type",
            "conversationType",
            default="",
        )
        or ""
    ).strip()
    if raw:
        return raw.casefold().replace("_", "").replace("-", "")
    channel_data = _field(activity, "channel_data", "channelData", default={})
    team = _field(channel_data, "team", default={})
    if _field(team, "id", default=""):
        return "channel"
    return "unknown"


class TeamsAdapter:
    """Thin boundary around Microsoft's official ``microsoft-teams-apps`` SDK."""

    def __init__(self, app: Any, runtime: AdapterRuntime):
        self.app = app
        self.runtime = runtime
        self.dispatcher = DebouncedDispatcher(runtime)
        self.allowed_users = whitelist_values("teams", "TEAMS_ALLOWED_USERS")
        self.allowed_tenants = whitelist_values("teams", "TEAMS_ALLOWED_TENANTS")
        self.allowed_conversations = whitelist_values(
            "teams", "TEAMS_ALLOWED_CONVERSATIONS"
        )
        self.message_limit = _positive_int_env("TEAMS_MESSAGE_LIMIT", "12000")
        self._adapter_closed = False

        # Official SDK surface: @app.on_message and ActivityContext.send().
        app.on_message(self._on_message)

    async def _on_message(self, ctx: Any) -> None:
        activity = getattr(ctx, "activity", None)
        if activity is None:
            logger.warning("忽略缺少 Activity 的 Teams 消息")
            return

        sender = _sender(activity)
        sender_id = str(_field(sender, "id", default="") or "").strip()
        sender_type = str(
            _field(
                sender,
                "type",
                "role",
                "user_role",
                "userRole",
                default="",
            )
            or ""
        ).casefold()
        recipient = _field(activity, "recipient", default={})
        recipient_id = str(_field(recipient, "id", default="") or "").strip()
        if not sender_id or sender_id == recipient_id or sender_type == "bot":
            return

        conversation = _field(activity, "conversation", default={})
        conversation_id = str(_field(conversation, "id", default="") or "").strip()
        if not conversation_id:
            logger.warning("忽略缺少 conversation ID 的 Teams Activity")
            return
        conversation_type = teams_conversation_type(activity)
        if conversation_type not in {"personal", "direct", "oneonone", "1:1"}:
            return

        try:
            identity = teams_identity(activity)
        except ValueError as exc:
            logger.warning("忽略无法识别用户的 Teams Activity：%s", exc)
            return
        aad_object_id = str(
            _field(sender, "aad_object_id", "aadObjectId", default="") or ""
        ).strip()
        if self.allowed_users and not {
            sender_id,
            aad_object_id,
            identity.user_id,
        }.intersection(self.allowed_users):
            logger.warning("忽略不在 TEAMS_ALLOWED_USERS 中的消息：%s", identity.key)
            return
        tenant_id = _tenant_id(activity)
        if self.allowed_tenants and tenant_id not in self.allowed_tenants:
            return
        if (
            self.allowed_conversations
            and conversation_id not in self.allowed_conversations
        ):
            return

        text = str(_field(activity, "text", default="") or "").strip()
        if not text:
            return

        async def send_text(reply: str) -> None:
            for chunk in split_message(reply, self.message_limit):
                await ctx.send(chunk)

        self.dispatcher.submit(
            conversation_key=f"{identity.key}/{conversation_id}",
            identity=identity,
            text=text,
            send_text=send_text,
            event_id=str(_field(activity, "id", default="") or "") or None,
            event_scope=tenant_id or "teams-app",
        )

    async def close_adapter(self) -> None:
        if self._adapter_closed:
            return
        self._adapter_closed = True
        try:
            result = self.app.stop()
            if hasattr(result, "__await__"):
                await result
        finally:
            await self.dispatcher.close()


def _teams_app_options() -> dict[str, Any]:
    """Map adapter-prefixed settings onto documented ``AppOptions`` fields."""

    client_id = (
        os.getenv("TEAMS_CLIENT_ID", "").strip()
        or os.getenv("CLIENT_ID", "").strip()
    )
    tenant_id = (
        os.getenv("TEAMS_TENANT_ID", "").strip()
        or os.getenv("TENANT_ID", "").strip()
    )
    client_secret = (
        os.getenv("TEAMS_CLIENT_SECRET", "").strip()
        or os.getenv("CLIENT_SECRET", "").strip()
    )
    managed_identity_client_id = (
        os.getenv("TEAMS_MANAGED_IDENTITY_CLIENT_ID", "").strip()
        or os.getenv("MANAGED_IDENTITY_CLIENT_ID", "").strip()
    )
    if not client_id or not tenant_id:
        raise ValueError(
            "TEAMS_CLIENT_ID and TEAMS_TENANT_ID must be configured "
            "(CLIENT_ID/TENANT_ID aliases are also accepted)"
        )

    options: dict[str, Any] = {
        "client_id": client_id,
        "tenant_id": tenant_id,
    }
    if client_secret:
        options["client_secret"] = client_secret
    if managed_identity_client_id:
        options["managed_identity_client_id"] = managed_identity_client_id
    cloud = os.getenv("TEAMS_CLOUD", "").strip()
    if cloud:
        # AppOptions expects a CloudEnvironment instance, not the environment
        # name string.  The SDK's resolver recognizes Public/USGov/USGovDoD/China.
        options["cloud"] = _teams_cloud_from_name(cloud)
    endpoint = os.getenv("TEAMS_MESSAGING_ENDPOINT", "").strip()
    if endpoint:
        options["messaging_endpoint"] = endpoint
    service_url = os.getenv("TEAMS_SERVICE_URL", "").strip()
    if service_url:
        options["service_url"] = service_url
    return options


async def start_teams_adapter(runtime: AdapterRuntime | None = None) -> None:
    """Start the official Teams SDK's authenticated ``/api/messages`` server."""

    if runtime is None:
        load_environment()
    if not _TEAMS_AVAILABLE:
        raise RuntimeError(
            "Teams adapter requires Microsoft's Teams SDK; "
            "install microsoft-teams-apps>=2.0.16,<3"
        )
    require_access_policy(
        "teams",
        "TEAMS_ALLOWED_USERS",
        "TEAMS_ALLOWED_TENANTS",
        "TEAMS_ALLOWED_CONVERSATIONS",
    )

    options = _teams_app_options()
    port = _positive_int_env(
        "TEAMS_PORT", os.getenv("PORT", "3978"), maximum=65535
    )
    owns_runtime = runtime is None
    active_runtime = runtime or await AdapterRuntime.create()
    adapter: TeamsAdapter | None = None
    app: Any | None = None
    try:
        app = _TeamsApp(**options)
        adapter = TeamsAdapter(app, active_runtime)
        logger.info("Teams Adapter 正在监听 /api/messages（端口 %s）", port)
        await app.start(port=port)
    finally:
        if adapter is not None:
            with suppress(Exception):
                await adapter.close_adapter()
        elif app is not None:
            with suppress(Exception):
                await app.stop()
        if owns_runtime:
            await active_runtime.close()
