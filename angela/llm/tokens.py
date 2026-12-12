"""Token estimates for the context budget when the server cannot count for us.

The estimate errs high: ASCII text averages about 3.5 characters per token in
common tokenizers, and CJK text close to one token per character.
"""
from __future__ import annotations

import json
from typing import Any

IMAGE_TOKENS = 1200
MESSAGE_OVERHEAD = 6


def estimate_text(text: str) -> int:
    ascii_chars = sum(1 for ch in text if ord(ch) < 128)
    return int(ascii_chars / 3.5 + (len(text) - ascii_chars)) + 1


def estimate_messages(messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None) -> int:
    total = 0
    for message in messages:
        total += MESSAGE_OVERHEAD
        content = message.get("content")
        if isinstance(content, str):
            total += estimate_text(content)
        elif isinstance(content, list):
            for part in content:
                if part.get("type") == "text":
                    total += estimate_text(str(part.get("text", "")))
                else:
                    total += IMAGE_TOKENS
        for call in message.get("tool_calls") or ():
            function = call.get("function") or {}
            total += estimate_text(str(function.get("name", ""))) + estimate_text(str(function.get("arguments", "")))
    if tools:
        total += estimate_text(json.dumps(tools, ensure_ascii=False))
    return total


def plain_text(messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None) -> str:
    """Everything the model reads, as one string, for a server-side tokenizer."""
    parts: list[str] = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            parts.extend(str(p.get("text", "")) for p in content if p.get("type") == "text")
        for call in message.get("tool_calls") or ():
            parts.append(json.dumps(call.get("function") or {}, ensure_ascii=False))
    if tools:
        parts.append(json.dumps(tools, ensure_ascii=False))
    return "\n".join(parts)
