"""Locate the writable home shared by the chatbot and its plugins."""
from __future__ import annotations

import os
from pathlib import Path


_PACKAGE_PARENT = Path(__file__).resolve().parents[3]


def application_home() -> Path:
    """Use an explicit home, the source checkout, or the installed app's XDG data directory."""
    configured = os.getenv("ANGELA_HOME")
    if configured:
        return Path(configured).expanduser().resolve()
    if (_PACKAGE_PARENT / "pyproject.toml").is_file():
        return _PACKAGE_PARENT
    data_root = os.getenv("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    return Path(data_root).expanduser().resolve() / "angela-chatbot"
