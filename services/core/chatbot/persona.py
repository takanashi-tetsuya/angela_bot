from __future__ import annotations

import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from services.core.chatbot.settings import resource_path
import tomllib
from typing import Any

from services.core.chatbot.prompts import (
    PERSONA_FALLBACK_SYSTEM,
    PRIVATE_MEMORY_EMERGENCY_REPLY,
    render_persona_prompt,
    render_persona_system_prompt,
)
from services.core.chatbot.llm.user_settings import UserModelSettingsStore, describe_user_settings
from services.core.chatbot.reply_language import reply_language_instruction
from packages.protocol.contracts.identity import PlatformIdentity
from services.core.chatbot.utils.logger import setup_logger


logger = setup_logger(__name__)


_session_profile: ContextVar[Path | None] = ContextVar("session_persona", default=None)


def angela_profile() -> Path:
    return resource_path("prompts/angela_initial.toml")


@contextmanager
def use_persona(path: Path):
    """Scope a platform's profile to this turn and its async child tasks."""
    token = _session_profile.set(path)
    try:
        yield
    finally:
        _session_profile.reset(token)


def _persona_path() -> Path:
    if override := _session_profile.get():
        return override
    configured = os.getenv("PERSONA_CONFIG_PATH", "prompts/persona.toml")
    return resource_path(configured)


def load_persona() -> dict[str, Any]:
    with _persona_path().open("rb") as handle:
        return tomllib.load(handle)


def _configured_persona() -> tuple[dict[str, Any], dict[str, Any]]:
    path = _persona_path()
    return _read_profile(path, path.stat().st_mtime_ns)


@lru_cache(maxsize=16)
def _read_profile(path: Path, mtime_ns: int) -> tuple[dict[str, Any], dict[str, Any]]:
    with path.open("rb") as handle:
        data = tomllib.load(handle)
    return data.get("persona", {}), data.get("rules", {})


def _persona_fields() -> dict[str, Any]:
    persona, legacy = _configured_persona()
    return {
        "name": persona.get("name", "Bot"),
        "description": persona.get("description", ""),
        "style": persona.get("style", legacy.get("style", "")),
        "perspective": persona.get("perspective"),
        "voice": persona.get("voice", legacy.get("voice")),
    }


def get_persona_names() -> tuple[str, ...]:
    """Names in the configured display label, e.g. 中文名（English / 日本語）."""
    label = str(_persona_fields()["name"])
    return tuple(name.strip() for name in re.split(r"[()/（）／]", label) if name.strip())


def get_reply_language() -> str:
    """A profile may specify a spoken reply language independent of the input."""
    try:
        persona, _ = _configured_persona()
        return str(persona.get("reply_language", ""))
    except (OSError, ValueError):
        return ""


def get_dynamic_persona_prompt() -> str:
    """Return identity context only; the auditor must not receive reply style."""
    try:
        fields = _persona_fields()
        perspective = fields.get("perspective")
        perspective_rows = (
            "\n".join(
                f"{key}: {value}"
                for key, value in perspective.items()
                if str(value).strip()
            )
            if isinstance(perspective, dict)
            else ""
        )
        return (
            "PERSONA IDENTITY\n"
            f"Name: {fields['name']}\n"
            f"Identity and personality: {fields['description']}\n"
            f"Perspective: {perspective_rows or 'Not configured.'}"
        )
    except Exception as exc:
        logger.error("读取 persona 失败: %s", exc)
        return "PERSONA IDENTITY\nName: Assistant\nIdentity and personality: Conversational assistant"


def get_dynamic_system_prompt(memory_context: str) -> str:
    """Combine fixed system rules with the swappable persona for chat APIs."""
    try:
        return render_persona_system_prompt(
            **_persona_fields(),
            memory_context=memory_context,
        )
    except Exception as exc:
        logger.error("读取 persona 失败: %s", exc)
        return PERSONA_FALLBACK_SYSTEM


def get_speaking_persona_prompt() -> str:
    """Character identity and voice for a user-facing message with its own task contract."""
    persona = render_persona_prompt(**_persona_fields())
    language = reply_language_instruction(get_reply_language())
    return "\n\n".join(filter(None, (persona, language)))


def get_private_memory_emergency_reply() -> str:
    return PRIVATE_MEMORY_EMERGENCY_REPLY


def get_persona_greeting() -> str:
    """Use the character's own first line for the local /start command."""
    try:
        persona, _legacy = _configured_persona()
        greeting = str(persona.get("greeting") or "").strip()
        if greeting:
            return greeting
        name = str(persona.get("name") or "").strip()
        if name:
            return f"你好，我是{name}。"
    except (OSError, ValueError) as exc:
        logger.error("读取角色问候失败: %s", type(exc).__name__)
    return "你好。今天想聊些什麼？"


def get_persona_fallback_address() -> str:
    """Only the mutable form of address; fallback facts remain system-owned."""
    try:
        persona, _legacy = _configured_persona()
        address = str(persona.get("fallback_address") or "").strip()
        return address[:32] if "\n" not in address else ""
    except Exception as exc:
        logger.error("读取 persona 称呼失败: %s", exc)
        return ""


def _parse_optional_number(value: str, parser: Any) -> Any:
    return None if value.casefold() in {"default", "inherit", "默认", "继承"} else parser(value)


def apply_model_setting(
    store: UserModelSettingsStore,
    identity: PlatformIdentity,
    args: list[str],
) -> str:
    """Platform-neutral implementation of the per-user ``/model`` command."""

    usage = (
        "可用设置：\n"
        "/model thinking inherit|auto|on|off\n"
        "/model thinking_budget <整数|default>\n"
        "/model temperature <0..2|default>\n"
        "/model top_p <0..1|default>\n"
        "/model max_tokens <整数|default>\n"
        "/model seed <整数|default>\n"
        "/model reset\n"
        "这些设置只影响当前平台 ID 的角色对话，不改变提取、审计和重写模型。"
    )
    if not args:
        return describe_user_settings(store.get(identity)) + "\n\n" + usage
    key = args[0].casefold()
    if key == "reset":
        settings = store.reset(identity)
        return "当前账号的模型覆盖已重置。\n" + describe_user_settings(settings)
    if len(args) != 2:
        return usage
    raw = args[1].strip()
    aliases = {
        "开启": "on",
        "打开": "on",
        "关闭": "off",
        "自动": "auto",
        "继承": "inherit",
    }
    try:
        if key == "thinking":
            settings = store.update(identity, thinking=aliases.get(raw.casefold(), raw.casefold()))
        elif key == "thinking_budget":
            settings = store.update(identity, thinking_budget=_parse_optional_number(raw, int))
        elif key == "temperature":
            settings = store.update(identity, temperature=_parse_optional_number(raw, float))
        elif key == "top_p":
            settings = store.update(identity, top_p=_parse_optional_number(raw, float))
        elif key == "max_tokens":
            settings = store.update(identity, max_tokens=_parse_optional_number(raw, int))
        elif key == "seed":
            settings = store.update(identity, seed=_parse_optional_number(raw, int))
        else:
            return usage
    except (TypeError, ValueError) as exc:
        return f"设置无效：{exc}\n\n{usage}"
    return "设置已保存，只对当前平台账号生效。\n" + describe_user_settings(settings)
