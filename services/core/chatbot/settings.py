"""Resolve writable application state separately from bundled chatbot resources."""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

from packages.protocol.contracts.paths import application_home

PACKAGE_ROOT = Path(__file__).resolve().parent
CHATBOT_DIRECTORIES = (Path("services/core/chatbot"), Path("core/chatbot"), Path("chatbot"))

PROJECT_ROOT = application_home()


def dotenv_paths():
    """Yield configuration files in environment precedence order."""
    for prefix in CHATBOT_DIRECTORIES:
        environment = PROJECT_ROOT / prefix / ".env"
        if environment.is_file():
            yield environment
            break
    yield PROJECT_ROOT / ".env"


def load_environment() -> None:
    """Explicit environment values take precedence over the two local files."""
    for path in dotenv_paths():
        load_dotenv(path)


def resource_path(value: str | Path, *, home: Path = PROJECT_ROOT) -> Path:
    """Read a home-relative override or the corresponding installed package resource."""
    path = Path(value).expanduser()
    if path.is_absolute():
        return path
    override = home / path
    if override.exists():
        return override
    package_path = next((path.relative_to(prefix) for prefix in CHATBOT_DIRECTORIES
                         if path.is_relative_to(prefix)), path)
    for prefix in CHATBOT_DIRECTORIES:
        installed_override = home / prefix / package_path
        if installed_override.exists():
            return installed_override
    bundled = PACKAGE_ROOT / package_path
    return bundled if bundled.exists() else override


def configure_local_storage(directory: Path, *, memory_directory: Path | None = None) -> None:
    """Give a local transport its own outbox and inbox so it cannot replay another transport’s deliveries."""
    if not directory.is_absolute():
        directory = PROJECT_ROOT / directory
    if memory_directory is None:
        os.environ.setdefault("AEVNEMA_DIALOG_DIR", str(directory / "dialog"))
    else:
        os.environ["AEVNEMA_DIALOG_DIR"] = str(PROJECT_ROOT / memory_directory)
    os.environ.setdefault("AEVNEMA_ROLE_STATE_PATH", str(directory / "role_state.sqlite"))
    for name, suffix in {
        "ADAPTER_EVENT_DB_PATH": "events.sqlite",
        "ADAPTER_DELIVERY_DB_PATH": "delivery.sqlite",
        "CONVERSATION_INBOX_DIR": "conversation_inbox",
        "USER_MODEL_SETTINGS_PATH": "model_settings.json",
    }.items():
        os.environ[name] = str(directory / suffix)
