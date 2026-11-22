"""Explicit reference to an existing provider credential; never copy the file."""
from __future__ import annotations

import os
from pathlib import Path
import tomllib
from urllib.parse import urlsplit


def _endpoint(value: str) -> tuple:
    url = urlsplit(value)
    if (url.scheme != "https" or not url.hostname or url.username or url.password
            or url.query or url.fragment):
        raise ValueError("credential reference requires a plain HTTPS endpoint")
    return url.scheme, url.hostname.lower(), url.port or 443, url.path.rstrip("/")


def referenced_api_key(base_url: str | None, *, project_root: Path) -> str:
    """Return a named key only for its configured endpoint, or empty if disabled.

    Environment opt-in is deliberately separate from normal model selection.
    Credentials never enter status metadata, artifacts, prompts or environment.
    """
    configured = os.getenv("AEVNEMA_CREDENTIAL_CONFIG", "").strip()
    provider_name = os.getenv("AEVNEMA_CREDENTIAL_PROVIDER", "").strip()
    if not configured and not provider_name:
        return ""
    if not configured or not provider_name:
        raise ValueError("credential config and provider must both be set")
    path = Path(configured)
    path = path if path.is_absolute() else project_root / path
    try:
        with path.open("rb") as stream:
            config = tomllib.load(stream)
    except Exception:
        raise ValueError("cannot read referenced credential configuration") from None
    providers = config.get("provider")
    if config.get("version") != 3 or not isinstance(providers, list):
        raise ValueError("credential reference requires provider config version 3")
    matches = [p for p in providers if isinstance(p, dict) and p.get("name") == provider_name]
    if len(matches) != 1 or matches[0].get("type") != "openai_compatible":
        raise ValueError("credential reference must select one OpenAI-compatible provider")
    selected = matches[0]
    if _endpoint(str(selected.get("base_url", ""))) != _endpoint(base_url or ""):
        raise ValueError("credential provider and requested model endpoints differ")
    key = selected.get("api_key", "")
    if not isinstance(key, str) or not key or any(ord(c) <= 32 or ord(c) >= 127 for c in key):
        raise ValueError("referenced provider credential is missing or invalid")
    return key
