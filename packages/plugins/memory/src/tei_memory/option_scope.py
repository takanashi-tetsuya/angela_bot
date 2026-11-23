"""Canonical teacher reply semantics and historical source-option boundaries.

Offsets count Unicode code points in the exact current body string. A source
option marker identifies bounded content, including action/internal thought;
canonical ``sp/@ana=urn:sennmem:teacher-linear`` determines a linear utterance.
Archived source markers never override that current TEI representation.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import re

from packages.plugins.memory.src.scenario_tei.source import annotate_row

FORMAT = "scenario-source-option-scope-v1"
_LITERAL_MARKER = r"\[(?:ns|s)[0-9]*[ \t]*\]"
_MARKER = re.compile(r"^[ \t]*(" + _LITERAL_MARKER + r")([^\r\n]*)$")
_HASH = re.compile(r"[0-9a-f]{64}")
_TEI = "{http://www.tei-c.org/ns/1.0}"
TEACHER_LINEAR_ANA = "urn:sennmem:teacher-linear"


def canonical_teacher_reply_mode(record):
    """Read an explicit canonical event, independently of archival controls.

    A linear teacher record has the same speech representation in every
    language. Partial conversion and remaining branch controls are rejected,
    rather than letting a localized or historical option change its meaning.
    SelectionGroup belongs to the enclosing story flow and is not consulted.
    """
    variants = record.findall(_TEI + "div[@type='language']")
    marked = [any(TEACHER_LINEAR_ANA in speech.get("ana", "").split()
                  for speech in part.findall(_TEI + "sp"))
              for part in variants]
    if not any(marked):
        return None
    if record.get("subtype") != "speech" or not all(marked):
        raise ValueError("Canonical teacher-linear must be speech in every language")
    for part in variants:
        children = list(part)
        speech = children[0] if len(children) == 1 else None
        if speech is None or speech.tag != _TEI + "sp":
            raise ValueError("Canonical teacher-linear needs exactly one speech element")
        speakers = speech.findall(_TEI + "speaker")
        paragraphs = speech.findall(_TEI + "p")
        if (len(speakers) != 1 or not "".join(speakers[0].itertext()).strip()
                or "".join(speakers[0].itertext()).strip() == "???"
                or len(paragraphs) != 1 or len(list(speech)) != 2
                or speech.findall(".//" + _TEI + "list")):
            raise ValueError("Canonical teacher-linear needs a named speaker and one paragraph, without a list")
        if marker_segments("".join(paragraphs[0].itertext())):
            raise ValueError("Canonical teacher-linear cannot retain option control markers")
    return "linear"


def bind_canonical_teacher_reply_mode(record, metadata):
    """Bind runtime metadata to the current XML, never to preserved source text."""
    mode = canonical_teacher_reply_mode(record)
    if "teacher_reply_mode" in metadata and metadata["teacher_reply_mode"] != mode:
        raise ValueError("Teacher reply metadata differs from canonical TEI")
    if mode is not None:
        metadata["teacher_reply_mode"] = mode
    return mode


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def marker_segments(text):
    """Return literal marker-bearing source lines, excluding line endings."""
    segments, cursor = [], 0
    for line in text.splitlines(keepends=True):
        value = line.rstrip("\r\n")
        match = _MARKER.fullmatch(value)
        if match:
            start = cursor + match.start(1)
            segments.append({"start": start, "end": cursor + len(value),
                             "marker": match[1], "text": text[start:cursor + len(value)]})
        cursor += len(line)
    return segments


def build_option_scope(source_record, languages, index):
    """Derive exact boundaries after the adapter verifies the approved overlay.

    Localized marker literals are retained independently. Their spelling/count
    never establishes cross-language branch equivalence. Korean presentation
    removes control markers, so its spans follow the existing parser's literal
    fragment concatenation instead of searching for repeated option text.
    """
    script = source_record.get("ScriptKr")
    if not isinstance(script, str):
        return None
    source_segments = marker_segments(script)
    if not source_segments:
        return None
    localized = {}
    for code, text in languages.items():
        if not isinstance(text, str):
            raise ValueError("Source actor option scope requires literal language strings")
        if code != "ko":
            segments = marker_segments(text)
        else:
            segments, fragments, cursor = [], [], 0
            for line in script.splitlines():
                annotation = annotate_row({**source_record, "ScriptKr": line}, index)
                if not annotation["text_ko"]:
                    continue
                value = annotation["text_ko"]
                if fragments:
                    cursor += 1  # annotate_row joins readable fragments with LF.
                match = _MARKER.fullmatch(line)
                if match:
                    segments.append({"start": cursor, "end": cursor + len(value),
                                     "marker": match[1], "text": value})
                fragments.append(value)
                cursor += len(value)
            if "\n".join(fragments) != text:
                raise ValueError("Source actor Korean option scope differs from current body")
        if segments:
            localized[code] = {"text_sha256": _sha(text), "segments": segments}
    if not localized:
        return None
    scope = {"format": FORMAT, "offset_unit": "unicode_code_points", "source_field": "ScriptKr",
             "source_sha256": _sha(script), "source_segments": source_segments, "languages": localized}
    validate_option_scope(scope, languages, source_script=script)
    return scope


def _validate_segments(segments, text=None):
    if not isinstance(segments, list) or not segments:
        raise ValueError("Source actor option scope needs explicit nonempty segments")
    previous = 0
    for segment in segments:
        if not isinstance(segment, dict) or set(segment) != {"start", "end", "marker", "text"}:
            raise ValueError("Source actor option scope segment fields differ")
        start, end = segment["start"], segment["end"]
        if (type(start) is not int or type(end) is not int or not 0 <= previous <= start < end
                or not isinstance(segment["text"], str) or len(segment["text"]) != end - start
                or not isinstance(segment["marker"], str)
                or re.fullmatch(_LITERAL_MARKER, segment["marker"]) is None):
            raise ValueError("Source actor option scope has invalid marker or offsets")
        if text is not None and (end > len(text) or text[start:end] != segment["text"]):
            raise ValueError("Source actor option scope literal differs from current body")
        previous = end


def validate_option_scope(scope, languages, *, source_script=None):
    """Reject stale, overlapping or invented spans before exposing metadata."""
    fields = {"format", "offset_unit", "source_field", "source_sha256", "source_segments", "languages"}
    if (not isinstance(scope, dict) or set(scope) != fields or scope["format"] != FORMAT
            or scope["offset_unit"] != "unicode_code_points" or scope["source_field"] != "ScriptKr"
            or not isinstance(scope["source_sha256"], str) or not _HASH.fullmatch(scope["source_sha256"])):
        raise ValueError("Source actor option scope identity differs")
    _validate_segments(scope["source_segments"], source_script)
    if source_script is not None:
        if (_sha(source_script) != scope["source_sha256"]
                or marker_segments(source_script) != scope["source_segments"]):
            raise ValueError("Source actor option scope differs from preserved source markers")
    if not isinstance(scope["languages"], dict) or not scope["languages"]:
        raise ValueError("Source actor option scope requires scoped languages")
    for code, view in scope["languages"].items():
        if (code not in languages or not isinstance(view, dict)
                or set(view) != {"text_sha256", "segments"}
                or view["text_sha256"] != _sha(languages[code])):
            raise ValueError("Source actor option scope language/hash differs from current body")
        _validate_segments(view["segments"], languages[code])
        if code != "ko" and view["segments"] != marker_segments(languages[code]):
            raise ValueError("Source actor option scope must retain every literal language marker")
    return deepcopy(scope)


def project_option_scope(scope, languages, language=None):
    """Expose bounded current body data, without archival raw ScriptKr text."""
    validate_option_scope(scope, languages)
    views = scope["languages"] if language is None else {language: scope["languages"][language]}
    return {"format": FORMAT, "offset_unit": "unicode_code_points",
            "attribution": "listed_option_segments_only", "branch_relationship": "not_inferred_from_markers",
            "does_not_assert_speech_or_selection": True, "source_field": "ScriptKr",
            "source_sha256": scope["source_sha256"], "languages": deepcopy(views)}
