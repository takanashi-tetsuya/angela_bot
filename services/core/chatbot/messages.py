"""Transport-neutral message formatting helpers."""

from difflib import SequenceMatcher
import re
from unicodedata import normalize

from services.core.chatbot.trace.live import active, emit


_SOURCE_HEADING = re.compile(r"(?:來源|来源|Sources)\n(?=\[\d+\])")
_PROMPT_TIMESTAMP_PREFIX = re.compile(
    r"\A(?:[ \t\r\n]*\[(?:Message|History) recorded at:[ \t]+"
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})"
    r"\][ \t]*(?:\r\n|\n|\r|\Z))+", re.IGNORECASE | re.ASCII,
)


def strip_prompt_timestamp_prefix(text: str) -> str:
    """Remove leading application timestamp labels echoed in model output."""
    match = _PROMPT_TIMESTAMP_PREFIX.match(text)
    return text[match.end():].lstrip("\r\n") if match else text


def interim_message_key(text: str) -> str:
    """Compare presentation variants without changing the outgoing text."""
    return " ".join(normalize("NFKC", text).split())


def similar_interim_messages(first: str, second: str) -> bool:
    # Short updates tend to share stock phrases. Compare only longer messages.
    left, right = first.replace(" ", ""), second.replace(" ", "")
    return (min(len(left), len(right)) >= 96
            and SequenceMatcher(None, left, right, autojunk=False).ratio() >= 0.88)


def _trace_chunks(chunks: list[str], limit: int) -> list[str]:
    if active():
        for index, chunk in enumerate(chunks, start=1):
            emit(
                "transport", "平台分段準備",
                data={"index": index, "total": len(chunks),
                      "limit": limit, "characters": len(chunk), "text": chunk},
            )
    return chunks


def split_message(text: str, limit: int) -> list[str]:
    """Split a message while preferring paragraph and word boundaries."""

    if limit < 1:
        raise ValueError("message limit must be positive")
    if len(text) <= limit:
        return _trace_chunks([text], limit)
    if _SOURCE_HEADING.match(text):
        # The general word-boundary heuristic may hard-wrap a long URL. Pack
        # source records as a unit when possible, otherwise keep each URL whole.
        heading, entries = text.split("\n", 1)
        current = heading
        chunks = []
        for entry in re.split(r"\n(?=\[\d+\])", entries):
            lines = entry.splitlines() if len(entry) + 1 + len(heading) > limit else [entry]
            for line in lines:
                if len(line) > limit:
                    raise ValueError("source line exceeds the platform message limit")
                if len(current) + 1 + len(line) > limit:
                    chunks.append(current)
                    current = line
                else:
                    current += "\n" + line
        return _trace_chunks([*chunks, current], limit)
    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        boundary = remaining.rfind("\n", 0, limit + 1)
        if boundary < limit // 2:
            boundary = remaining.rfind(" ", 0, limit + 1)
        if boundary < limit // 2:
            boundary = limit
        chunks.append(remaining[:boundary])
        remaining = remaining[boundary:].lstrip("\n ")
    return _trace_chunks(chunks, limit)


def split_reply_paragraphs(text: str, *, max_messages: int = 3) -> list[str]:
    """Turn reply line breaks into at most three complete outbound messages.

    Transport limits may still require a platform adapter to split an
    exceptionally long message. No answer text is discarded here.
    """

    if max_messages < 1:
        raise ValueError("max_messages must be positive")
    # A web answer's generated source footer is one unit. Keep each title and
    # its URL on separate lines and send the heading with the actual entries.
    boundary = re.search(r"\n\n" + _SOURCE_HEADING.pattern, text)
    if boundary:
        if max_messages == 1:
            return [text.strip()]
        body = text[:boundary.start()]
        footer = text[boundary.start():].strip()
        return [*split_reply_paragraphs(body, max_messages=max_messages - 1), footer]
    paragraphs = [
        part.strip() for part in re.split(r"(?:\r\n|\r|\n)+", text) if part.strip()
    ]
    if len(paragraphs) <= max_messages:
        return paragraphs
    return paragraphs[: max_messages - 1] + [
        " ".join(paragraphs[max_messages - 1 :])
    ]
