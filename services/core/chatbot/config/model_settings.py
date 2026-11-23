"""Locate the selected model profile and its bundled default."""
from __future__ import annotations

import os
from pathlib import Path

from services.core.chatbot.settings import PROJECT_ROOT, resource_path


def model_config_path(project_root: Path = PROJECT_ROOT) -> Path:
    return resource_path(os.getenv("MODEL_CONFIG_PATH", "config/openai_tiered.toml"), home=project_root)
