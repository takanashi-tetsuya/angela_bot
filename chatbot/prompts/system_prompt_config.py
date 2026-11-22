"""Load fixed system prompts from their dedicated TOML configuration file."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
import tomllib


SYSTEM_PROMPT_PATH = Path(__file__).resolve().parent / "system_prompts.toml"


@lru_cache(maxsize=1)
def _system_prompts() -> dict[str, object]:
    with SYSTEM_PROMPT_PATH.open("rb") as handle:
        return tomllib.load(handle)


def system_prompt_value(section: str, name: str) -> str:
    """Fail fast when a required fixed instruction is absent or malformed."""
    group = _system_prompts()[section]
    if not isinstance(group, dict):
        raise TypeError(f"system prompt section {section!r} must be a table")
    value = group[name]
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"system prompt {section}.{name} must be nonempty text")
    return value
