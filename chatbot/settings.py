"""Resolve writable application state separately from bundled chatbot resources."""
from __future__ import annotations

from pathlib import Path

from dotenv import load_dotenv

from plugin_api.paths import application_home

PACKAGE_ROOT = Path(__file__).resolve().parent

PROJECT_ROOT = application_home()


def load_environment() -> None:
    """Explicit environment values take precedence over the two local files."""
    load_dotenv(PROJECT_ROOT / "chatbot" / ".env")
    load_dotenv(PROJECT_ROOT / ".env")


def resource_path(value: str | Path, *, home: Path = PROJECT_ROOT) -> Path:
    """Read a home-relative override or the corresponding installed package resource."""
    path = Path(value).expanduser()
    if path.is_absolute():
        return path
    override = home / path
    if override.exists():
        return override
    package_path = path.relative_to("chatbot") if path.is_relative_to("chatbot") else path
    bundled = PACKAGE_ROOT / package_path
    return bundled if bundled.exists() else override
