"""Mechanical display policy for a source reply with exactly one option."""
from __future__ import annotations

import re

from .source import annotate_row

OPTION_PREFIX = re.compile(r"(?m)^[ \t]*\[(?:ns|s)[0-9]*[ \t]*\][ \t]*")
TEACHER_NAMES = {"ko": "선생님", "ja": "先生", "th": "先生", "zh-Hant": "老師", "en": "Sensei"}
LINEAR_ANA = "urn:sennmem:teacher-linear"


def require_single_option(source: dict, index: int) -> None:
    """Use the original script, never a localized list's item count alone."""
    script = source.get("ScriptKr")
    if not isinstance(script, str) or len(OPTION_PREFIX.findall(script)) != 1:
        raise ValueError("Linear teacher reply requires exactly one original source option")
    for line in script.splitlines():
        if not OPTION_PREFIX.match(line) and annotate_row({**source, "ScriptKr": line}, index)["text_ko"]:
            raise ValueError("Linear teacher reply cannot absorb another readable source fragment")


def clean_single_option(text: str) -> str:
    """Remove one UI prefix and its separator; retain every payload character."""
    if not isinstance(text, str) or len(OPTION_PREFIX.findall(text)) > 1:
        raise ValueError("Linear teacher reply cannot contain multiple localized options")
    return OPTION_PREFIX.sub("", text, count=1)
