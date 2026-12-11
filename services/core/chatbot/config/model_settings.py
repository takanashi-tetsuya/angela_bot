"""Locate the selected model profile and its bundled default."""
from __future__ import annotations

import os
from pathlib import Path
import re
import tomllib
from urllib.parse import urlsplit

from services.core.chatbot.settings import PROJECT_ROOT, resource_path
from services.core.chatbot.deployment import read_deployment
from services.core.chatbot.llm.sse import is_loopback_http

_CONNECTION_KEYS = {"api_key", "api_key_env", "base_url", "protocol"}
_SUPPORTED_PROTOCOLS = {"openai", "gemini", "codex_cli"}
_RESERVED_BODY_KEYS = {"api_key", "authorization", "model", "messages", "stream", "stream_options"}


def _table(value, label):
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a TOML table")
    return value


def _merge(*layers):
    merged, extra_body = {}, {}
    for layer in layers:
        for key, value in layer.items():
            if key == "extra_body":
                extra_body.update(_table(value, "extra_body"))
            else:
                merged[key] = value
    if extra_body:
        merged["extra_body"] = extra_body
    return merged


def _provider_route(profile, layers):
    defaults, task, route = layers
    selector = {**defaults, **task, **route}
    if _CONNECTION_KEYS & selector.keys():
        raise ValueError("With [providers], put protocol, base_url and api_key_env in the provider table; store keys in .env")
    name = selector.get("provider")
    providers = _table(profile["providers"], "providers")
    if not isinstance(name, str) or name not in providers:
        raise ValueError("Each engine route must reference a defined [providers.<name>] table")
    label = f"providers.{name}"
    provider = _table(providers[name], label)
    protocol = provider.get("protocol")
    if not isinstance(protocol, str) or protocol not in _SUPPORTED_PROTOCOLS:
        raise ValueError(f"{label}.protocol must be one of: openai, gemini, codex_cli")
    if {"api_key", "provider"} & provider.keys():
        raise ValueError(f"{label} must use api_key_env for credentials and protocol for the transport")

    key_env = provider.get("api_key_env")
    if key_env is not None and (not isinstance(key_env, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key_env)):
        raise ValueError(f"{label}.api_key_env must name an environment variable, not contain a key")
    base = provider.get("base_url")
    if protocol == "codex_cli":
        if base is not None or key_env is not None:
            raise ValueError(f"{label} uses CLI authentication and cannot set base_url or api_key_env")
    elif base is not None or protocol == "openai":
        try:
            if not isinstance(base, str) or any(char.isspace() for char in base):
                raise ValueError
            url = urlsplit(base)
            if (not url.hostname or url.username is not None or url.password is not None
                    or "?" in base or "#" in base or "\\" in base
                    or url.port == 0 or not (url.scheme == "https" or is_loopback_http(base))):
                raise ValueError
        except ValueError:
            raise ValueError(f"{label}.base_url must be HTTPS or loopback HTTP, without credentials, query or fragment") from None
    if protocol != "codex_cli" and key_env is None and not (protocol == "openai" and is_loopback_http(base)):
        raise ValueError(f"{label}.api_key_env is required for remote providers")

    merged = _merge(defaults, provider, task, route)
    if _RESERVED_BODY_KEYS & {key.lower() for key in merged.get("extra_body", {})}:
        raise ValueError(f"{label}: extra_body cannot set credentials, the model, messages or streaming controls")
    merged.pop("protocol")
    return dict(merged, provider=protocol, provider_name=name)


def model_routes(profile, task: str) -> list[dict]:
    """Resolve generation options and provider connections without loading credentials."""
    value = _table(profile.get("engines", {}), "engines").get(task, [])
    routes = value if isinstance(value, list) else [value]
    defaults = _table(profile.get("defaults", {}), "defaults")
    task_defaults = _table(profile.get("task_defaults", {}), "task_defaults")
    task_layer = _table(task_defaults.get(task, {}), f"task_defaults.{task}")
    resolved = []
    for route in routes:
        layers = defaults, task_layer, _table(route, f"engines.{task}")
        merged = _provider_route(profile, layers) if "providers" in profile else _merge(*layers)
        model = merged.get("model")
        if not isinstance(model, str) or not model.strip():
            raise ValueError(f"Each engines.{task} route requires a model ID")
        resolved.append(merged)
    return resolved


def model_config_path(project_root: Path = PROJECT_ROOT, *, environ=None) -> Path:
    if environ is None:
        environ = os.environ
    profile = read_deployment(project_root).model_profile or environ.get("MODEL_CONFIG_PATH") or "config/openai.toml"
    return resource_path(profile, home=project_root)


def read_model_profile(project_root: Path = PROJECT_ROOT, *, environ=None) -> dict:
    with model_config_path(project_root, environ=environ).open("rb") as handle:
        profile = tomllib.load(handle)
    _table(profile.get("runtime", {}), "runtime")
    _table(profile.get("engines", {}), "engines")
    return profile
