"""Locate the selected model profile and its bundled default."""
from __future__ import annotations

import os
from pathlib import Path

from services.core.chatbot.settings import PROJECT_ROOT, resource_path
from services.core.chatbot.deployment import read_deployment


def model_config_path(project_root: Path = PROJECT_ROOT) -> Path:
    profile = read_deployment(project_root).model_profile or os.getenv("MODEL_CONFIG_PATH", "config/openai_tiered.toml")
    return resource_path(profile, home=project_root)
