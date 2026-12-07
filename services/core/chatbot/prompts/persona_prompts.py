"""Swappable character identity and speaking style, without evidence policy."""

from __future__ import annotations

from typing import Any, Mapping


PERSONA_PROMPT_TEMPLATE = """PERSONA
Name: {name}
Identity and personality: {description}
Perspective: {perspective}
Address and style: {style}
Voice: {voice}"""


def _render_section(values: Mapping[str, Any] | None) -> str:
    if not isinstance(values, Mapping):
        return "Not configured."
    lines = [f"{key}: {value}" for key, value in values.items() if str(value).strip()]
    return "\n".join(lines) if lines else "Not configured."


def render_persona_prompt(
    *,
    name: str,
    description: str,
    style: str,
    perspective: Mapping[str, Any] | None = None,
    voice: Mapping[str, Any] | None = None,
) -> str:
    """Render only replaceable persona data; never include memory or safety rules."""
    return PERSONA_PROMPT_TEMPLATE.format(
        name=name,
        description=description,
        style=style,
        perspective=_render_section(perspective),
        voice=_render_section(voice),
    )


__all__ = ("PERSONA_PROMPT_TEMPLATE", "render_persona_prompt")
