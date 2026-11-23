"""Inspect optional keyword capabilities without swallowing errors from a call."""
from __future__ import annotations

import inspect
from typing import Any


def accepts_keyword(call: Any, name: str) -> bool:
    """Keep older engines/test doubles compatible without masking call errors."""

    try:
        parameters = inspect.signature(call).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        item.kind is inspect.Parameter.VAR_KEYWORD or item.name == name
        for item in parameters
    )
