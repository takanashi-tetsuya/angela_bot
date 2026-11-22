"""Bounded English instructions assembled from common and task specific parts.

The former unified prompt remains readable for historical receipts. New calls
select exactly one task; the other tasks' output permissions are not included.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
import re


PROFILE = "unified-english-v1"
LEGACY_PROFILE = PROFILE
MODULAR_PROFILE = "modular-english-v1"
MAX_PROMPT_WORDS = 500
# The CLI envelope adds instructions and two JSON property names. Reserve more
# than its present lexical count, and test the complete emitted request too.
TRANSPORT_RESERVED_WORDS = 40
TASKS = ("core", "identity", "graph", "claim_review", "language", "review", "canonical")
_PROMPT_ROOT = Path(__file__).resolve().parents[2] / "prompts"
DEFAULT_PROMPT = _PROMPT_ROOT / "tei_stream_unified.txt"
DEFAULT_COMMON_PROMPT = _PROMPT_ROOT / "tei_stream/common.txt"
DEFAULT_TASK_PROMPTS = {role: _PROMPT_ROOT / f"tei_stream/{role}.txt" for role in TASKS}


def word_counts(text: str) -> dict[str, int]:
    """Report whitespace and conservative lexical counts, including field names."""
    return {
        "whitespace_words": len(text.split()),
        "lexical_words": len(re.findall(r"[A-Za-z0-9]+(?:'[A-Za-z0-9]+)?", text)),
    }


def _validate_text(text: str, *, label: str, word_limit: int) -> dict[str, int]:
    if not isinstance(text, str) or not text.strip() or not re.search(r"[A-Za-z]", text):
        raise ValueError(f"{label} must contain nonempty instructions")
    if not text.isascii() or any(ord(ch) < 32 and ch not in "\n\r\t" for ch in text) or "\x7f" in text:
        raise ValueError(f"{label} must use printable ASCII text")
    counts = word_counts(text)
    if max(counts.values()) > word_limit:
        raise ValueError(f"{label} must contain at most {word_limit} words")
    return counts


def validate_unified_prompt(text: str) -> dict:
    """Validate a historical unified prompt without relabeling its profile.

    ASCII is a format check; English wording is reviewed in the source file.
    Dynamic source text, JSON data and the output schema are separate inputs.
    """
    counts = _validate_text(text, label="Unified English prompt", word_limit=MAX_PROMPT_WORDS)
    return {"profile": LEGACY_PROFILE, "language": "en", "word_limit": MAX_PROMPT_WORDS, **counts}


def load_unified_prompt(path: str | Path | None = None) -> str:
    """Read the legacy prompt byte faithfully for compatibility and replay."""
    text = Path(DEFAULT_PROMPT if path is None else path).read_bytes().decode("utf-8")
    validate_unified_prompt(text)
    return text


def _require_role(role: str) -> None:
    if not isinstance(role, str) or role not in TASKS:
        raise ValueError(f"Unknown prompt task: {role!r}; expected one of {TASKS}")


def validate_task_prompt(text: str, role: str) -> dict:
    """Check the assembled instruction, leaving room for the CLI envelope."""
    _require_role(role)
    instruction_limit = MAX_PROMPT_WORDS - TRANSPORT_RESERVED_WORDS
    counts = _validate_text(text, label="Assembled English task prompt", word_limit=instruction_limit)
    return {"profile": MODULAR_PROFILE, "role": role, "language": "en", "word_limit": MAX_PROMPT_WORDS,
            "instruction_word_limit": instruction_limit,
            "transport_reserved_words": TRANSPORT_RESERVED_WORDS, **counts}


def _task_bundle(role: str, common_path: str | Path | None, task_path: str | Path | None) -> tuple[str, dict]:
    _require_role(role)
    paths = {"common": Path(DEFAULT_COMMON_PROMPT if common_path is None else common_path).resolve(),
             "task": Path(DEFAULT_TASK_PROMPTS[role] if task_path is None else task_path).resolve()}
    raw = {key: path.read_bytes() for key, path in paths.items()}
    texts = {key: data.decode("utf-8") for key, data in raw.items()}
    for key, text in texts.items():
        _validate_text(text, label=f"{key.title()} English prompt", word_limit=MAX_PROMPT_WORDS)
    # Source hashes bind exact bytes. This explicit whitespace-only composition
    # is independently reconstructable from those bound source components.
    assembled = texts["common"].rstrip() + "\n\n" + texts["task"].strip() + "\n"
    validation = validate_task_prompt(assembled, role)
    sha = lambda value: hashlib.sha256(value).hexdigest()
    parts = {key: {"path": str(paths[key]), "sha256": sha(raw[key]), "bytes": len(raw[key]),
                   **word_counts(texts[key])} for key in paths}
    manifest = {**validation, "assembly": "common.rstrip() + LF + LF + task.strip() + LF", "separator": "\n\n",
                "common": parts["common"], "task": parts["task"],
                "sha256": sha(assembled.encode("utf-8")),
                "assembled_sha256": sha(assembled.encode("utf-8")),
                "assembled_bytes": len(assembled.encode("utf-8")),
                "common_path": str(paths["common"]), "common_sha256": parts["common"]["sha256"],
                "task_path": str(paths["task"]), "task_sha256": parts["task"]["sha256"]}
    return assembled, manifest


def load_task_prompt(role: str, common_path: str | Path | None = None,
                     task_path: str | Path | None = None) -> str:
    """Assemble common rules and only the selected task's instructions."""
    return _task_bundle(role, common_path, task_path)[0]


def task_prompt_manifest(role: str, common_path: str | Path | None = None,
                         task_path: str | Path | None = None) -> dict:
    """Bind both exact source files, assembly rule, and emitted instruction."""
    return _task_bundle(role, common_path, task_path)[1]
