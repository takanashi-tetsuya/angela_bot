"""Which transports exist and how to start them. Each is imported only when enabled."""
from __future__ import annotations

import importlib
from collections.abc import Awaitable, Callable

from ._support import AdapterRuntime

PLATFORMS: dict[str, str] = {
    name: f"start_{name}_adapter"
    for name in ("telegram", "qq", "discord", "slack", "teams", "lark", "wecom", "dingtalk",
                 "line", "whatsapp", "messenger", "google_chat", "xmpp", "matrix")
}


def starter(name: str) -> Callable[[AdapterRuntime], Awaitable[None]]:
    key = name.replace("-", "_")
    if key not in PLATFORMS:
        raise ValueError(f"unknown platform {name!r}; known: {', '.join(sorted(PLATFORMS))}")
    module = importlib.import_module(f"angela.surfaces.platforms.{key}")
    return getattr(module, PLATFORMS[key])
