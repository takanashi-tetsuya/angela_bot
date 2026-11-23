"""Swappable character identity and speaking style, without evidence policy."""

from __future__ import annotations

from typing import Any, Mapping


PERSONA_PROMPT_TEMPLATE = """【人格提示詞】
名字：{name}
身份與性格：{description}
角色設定：{perspective}
稱呼與語氣：{style}
表達方式：{voice}"""


def _render_section(values: Mapping[str, Any] | None) -> str:
    if not isinstance(values, Mapping):
        return "未配置。"
    lines = [f"{key}：{value}" for key, value in values.items() if str(value).strip()]
    return "\n".join(lines) if lines else "未配置。"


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
