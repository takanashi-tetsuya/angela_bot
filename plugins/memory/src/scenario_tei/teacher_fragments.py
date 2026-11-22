"""Literal guards for explicitly approved multi-part Teacher utterances.

These functions classify no records. A caller must supply a source-bound policy
decision and the complete desired text; there is no automatic joining policy.
"""
from __future__ import annotations

import re
from collections.abc import Sequence

from .source import annotate_row
from .teacher_linear import OPTION_PREFIX


QUOTE_PAIRS = (("\"", "\""), ("'", "'"), ("“", "”"), ("‘", "’"), ("「", "」"), ("『", "』"))
_ANY_OPTION = re.compile(r"\[(?:ns|s)[0-9]*[ \t]*\]")


def source_fragment_count(source: dict, index: int) -> int:
    """Count >=2 pure, readable option fragments in original ScriptKr.

    Non-readable controls may coexist. Any other readable line, an empty
    option, malformed option syntax or a single option is refused. This is a
    necessary syntax guard, never evidence that the options form one sentence.
    """
    if type(source) is not dict or not isinstance(source.get("ScriptKr"), str):
        raise ValueError("Teacher fragments require original ScriptKr text")
    if type(index) is not int or index < 0:
        raise ValueError("Teacher fragment source index must be nonnegative")
    script = source["ScriptKr"]
    count = 0
    for line in script.splitlines():
        parsed = annotate_row({**source, "ScriptKr": line}, index)
        if OPTION_PREFIX.match(line):
            if parsed["kind"] not in {"speech", "choice"} or parsed["speaker"] or not parsed["text_ko"].strip():
                raise ValueError("Teacher source options must be pure readable fragments")
            count += 1
        elif parsed["text_ko"]:
            raise ValueError("Teacher fragments cannot absorb another readable source fragment")
    if count < 2 or count != len(OPTION_PREFIX.findall(script)):
        raise ValueError("Teacher fragments require at least two original source options")
    return count


def validate_fragment_join(parts: Sequence[str], after: str) -> None:
    """Require exact ordered payloads, with only explicitly chosen seams.

    Only outer CR/LF and one leading UI marker with its separator may be
    removed from a part. Internal CR/LF and surviving UI markers are refused.
    If parts each have an outer quote pair, all must use the same pair and the
    result retains exactly one such pair. Internal punctuation and quote marks
    remain literal. At each part boundary the supplied result may insert zero
    or one ASCII space; no language-specific choice is made here.
    """
    if (isinstance(parts, (str, bytes)) or not isinstance(parts, Sequence)
            or len(parts) < 2 or not all(isinstance(part, str) for part in parts)
            or not isinstance(after, str)):
        raise ValueError("Teacher fragment join requires at least two text parts and explicit after")
    cleaned = []
    wrappers = []
    suffix = ""
    for position, part in enumerate(parts):
        text = part.strip("\r\n")
        text = OPTION_PREFIX.sub("", text, count=1)
        if not text.strip() or "\r" in text or "\n" in text or _ANY_OPTION.search(text):
            raise ValueError("Teacher fragment payload is empty or contains internal lines/option markers")
        # A final quoted fragment may already have literal ASCII spaces after
        # its closing quote. Keep those spaces outside the collapsed wrapper;
        # do not strip other whitespace or move it into the spoken payload.
        if position == len(parts) - 1:
            without_spaces = text.rstrip(" ")
            if without_spaces != text and any(
                    len(without_spaces) >= 2 and without_spaces.startswith(pair[0])
                    and without_spaces.endswith(pair[1]) for pair in QUOTE_PAIRS):
                suffix = text[len(without_spaces):]
                text = without_spaces
        cleaned.append(text)
        wrappers.append(next((pair for pair in QUOTE_PAIRS
                              if len(text) >= 2 and text.startswith(pair[0]) and text.endswith(pair[1])), None))
    if any(pair is not None for pair in wrappers):
        pair = wrappers[0]
        if pair is None or any(wrapper != pair for wrapper in wrappers):
            raise ValueError("Teacher fragment outer quotes must be uniform across every item")
        payloads = [text[len(pair[0]):-len(pair[1])] for text in cleaned]
        if any(not text.strip() for text in payloads):
            raise ValueError("Teacher fragment quoted payload must be readable")
        pattern = (re.escape(pair[0]) + " ?".join(re.escape(text) for text in payloads)
                   + re.escape(pair[1]) + re.escape(suffix))
    else:
        pattern = " ?".join(re.escape(text) for text in cleaned)
    if re.fullmatch(pattern, after) is None:
        raise ValueError("Teacher fragment after must preserve ordered literal payloads and zero/one-space seams")
