"""Lossless scenario input and conservative, mechanical ScriptKr annotation.

Original records remain untouched. Parsed text is only a presentation aid;
ScriptKr, all four translations, and every original metadata field remain in
``SourceData.records`` for exact-value round trips. No identities or branch
connections are inferred from context, selection numbers, or slot positions.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any


LANGUAGE_FIELDS = {"ScriptKr": "ko", "TextJp": "ja", "TextTh": "th", "TextTw": "zh-Hant", "TextEn": "en"}
SOURCE_FIELDS = ("GroupId", "SelectionGroup", "BGMId", "Transition", "BGName", "BGEffect", "ScriptKr", "TextJp", "TextTh", "TextTw", "TextEn", "VoiceId", "TeenMode")
INTEGER_FIELDS = ("GroupId", "SelectionGroup", "BGMId", "Transition", "BGName", "BGEffect", "VoiceId")
KINDS = ("title", "place", "speech", "narration", "choice", "stage")
_INVALID_XML = re.compile("[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
_ACTOR = re.compile(r"^[0-9]+$")
_PORTRAIT = re.compile(r"(?:[0-9]+|S2(?:_[0-9]+)?)", re.IGNORECASE)
_SELECTION = re.compile(r"^\[(ns|s)([0-9]*)\](.*)$", re.DOTALL)
_STAGE_COMMANDS = frozenset({"#wait", "#all", "#clearst", "#zmc", "#fontsize", "#bgshake", "#continued", "#hidemenu", "#showmenu", "#video", "#zmlt", "#fx", "#touch", "#videons2"})
_SLOT_COMMANDS = frozenset({"em", "a", "h", "stiff", "closeup", "greeting", "hophop", "d", "shake", "m3", "al", "hide", "ar", "jump", "m1", "m5", "dl", "dr", "black", "m2", "m4", "sig", "fx", "falldownl", "falldownr", "white"})


@dataclass(frozen=True)
class SourceData:
    records: list[dict[str, Any]]
    groups: dict[int, list[int]]
    global_indices: list[int]
    provenance: dict[str, Any]


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("Source JSON contains a nonfinite number")
    return value


def group_records(records: list[dict[str, Any]]) -> dict[int, list[int]]:
    """Map each GroupId to global indices, retaining first-seen group order."""
    groups: dict[int, list[int]] = {}
    for index, record in enumerate(records):
        group_id = record.get("GroupId")
        if type(group_id) is not int:
            raise ValueError(f"Source row {index}: GroupId must be an integer")
        groups.setdefault(group_id, []).append(index)
    return groups


def load_source(path: str | Path) -> SourceData:
    """Read one JSON record array and describe its provenance without writes."""
    path = Path(path)
    original = path.read_bytes()
    records = json.loads(original, parse_float=_finite_float,
                         parse_constant=lambda value: (_ for _ in ()).throw(ValueError("Source JSON contains a nonfinite number")))
    if not isinstance(records, list):
        raise ValueError("Scenario source must be a JSON array")
    empty = Counter({field: 0 for field in LANGUAGE_FIELDS})
    field_presence, invalid_fields, invalid_codepoints = Counter(), Counter(), Counter()
    for index, record in enumerate(records):
        if not isinstance(record, dict) or any(field not in record for field in SOURCE_FIELDS):
            raise ValueError(f"Source row {index}: all thirteen source fields are required")
        if any(type(record[field]) is not int for field in INTEGER_FIELDS):
            raise ValueError(f"Source row {index}: numeric metadata fields must be integers")
        if type(record["TeenMode"]) is not bool:
            raise ValueError(f"Source row {index}: TeenMode must be a boolean")
        if any(not isinstance(record[field], str) for field in LANGUAGE_FIELDS):
            raise ValueError(f"Source row {index}: language fields must be strings, including empty strings")
        field_presence.update(record.keys())
        for field, value in record.items():
            if isinstance(value, str):
                invalid = _INVALID_XML.findall(value)
                if invalid:
                    invalid_fields[field] += 1
                    invalid_codepoints.update(f"U+{ord(character):04X}" for character in invalid)
            if field in LANGUAGE_FIELDS and value == "":
                empty[field] += 1
    groups = group_records(records)
    sizes = [len(indices) for indices in groups.values()]
    seen, previous, reentries = set(), None, 0
    for record in records:
        group_id = record["GroupId"]
        if group_id != previous:
            reentries += int(group_id in seen)
            seen.add(group_id)
        previous = group_id
    provenance = {
        "source_path": str(path.resolve()), "source_sha256": hashlib.sha256(original).hexdigest(),
        "source_bytes": len(original), "row_count": len(records), "group_count": len(groups),
        "group_size_min": min(sizes, default=0), "group_size_max": max(sizes, default=0),
        "noncontiguous_group_reentries": reentries,
        "language_fields": dict(LANGUAGE_FIELDS), "field_presence": dict(field_presence),
        "empty_language_fields": dict(empty),
        "all_language_fields_empty_rows": sum(all(record[field] == "" for field in LANGUAGE_FIELDS) for record in records),
        "nonzero_selection_group_rows": sum(record["SelectionGroup"] != 0 for record in records),
        "max_selection_group": max((record["SelectionGroup"] for record in records), default=0),
        "invalid_xml_character_count": sum(invalid_codepoints.values()),
        "invalid_xml_codepoints": dict(invalid_codepoints), "invalid_xml_rows_by_field": dict(invalid_fields),
        "index_basis": "zero-based position in the complete source array",
    }
    return SourceData(records, groups, list(range(len(records))), provenance)


def annotate_row(row: dict[str, Any], index: int) -> dict[str, Any]:
    """Extract all readable ScriptKr payloads without guessing speakers/links.

    Inline display markup, punctuation, and payload semicolons are preserved.
    Named ``#na`` forms are speech; unlabelled narration stays unlabelled.
    Numbered s/ns markers denote source option syntax only, never inferred TEI
    editorial alternatives or links to SelectionGroup values. Mixed speakers
    produce an empty scalar speaker and ``uncertain=True`` for explicit syntax
    review. Translation coverage cannot establish a missing Korean speaker or
    dialogue delimiter; source disagreements are flagged without repairing them.
    """
    if type(index) is not int or index < 0:
        raise ValueError("Annotation index must be a nonnegative global integer")
    script = row.get("ScriptKr")
    selection_group = row.get("SelectionGroup")
    if not isinstance(script, str) or type(selection_group) is not int:
        raise ValueError("ScriptKr must be text and SelectionGroup must be an integer")
    fragments: list[tuple[str, str, str]] = []
    commands: list[str] = []
    uncertain = False
    markers = []
    evidence = []
    for raw in script.splitlines():
        if not raw.strip():
            continue
        if len(evidence) < 4:
            evidence.append(raw[:180])
        line = raw.lstrip()
        head = line.split(";", 1)[0]
        lower = head.casefold()
        if head.startswith("#"):
            commands.append(raw)
            if lower in ("#title", "#ending", "#nextepisode", "#place"):
                parts = line.split(";", 1)
                if len(parts) == 2 and parts[1]:
                    fragments.append(("place" if lower == "#place" else "title", "", parts[1]))
            elif lower == "#na":
                parts = line.split(";", 2)
                if len(parts) == 2 and parts[1]:
                    fragments.append(("narration", "", parts[1]))
                elif len(parts) == 3 and parts[2]:
                    speaker, text = parts[1], parts[2]
                    extra = text.split(";", 1)
                    if len(extra) == 2 and _PORTRAIT.fullmatch(extra[0].strip()):
                        # Six source rows explicitly include an extra portrait
                        # code in #na; preserve the raw form for review.
                        text = extra[1]
                        uncertain = True
                    if text:
                        fragments.append(("speech" if speaker else "narration", speaker, text))
            elif lower in ("#st", "#stm", "#str"):
                parts = line.split(";", 4)
                if len(parts) == 5 and parts[4].strip():
                    fragments.append(("narration", "", parts[4]))
                elif len(parts) != 5:
                    uncertain = True
            elif re.fullmatch(r"#[0-9]+", head):
                parts = line.split(";", 2)
                if len(parts) < 2 or parts[1].casefold() not in _SLOT_COMMANDS:
                    uncertain = True
            elif lower not in _STAGE_COMMANDS:
                uncertain = True
            continue
        if _ACTOR.fullmatch(head):
            parts = line.split(";", 3)
            if len(parts) == 4 and parts[3]:
                fragments.append(("speech", parts[1], parts[3]))
                uncertain |= parts[3].startswith(";")
            else:
                commands.append(raw)
                if len(parts) == 3 and parts[2] and not _PORTRAIT.fullmatch(parts[2].strip()):
                    # Ten original rows omit the separator between portrait
                    # code and dialogue. Keep the entire line visible as
                    # unattributed text; do not guess that missing boundary.
                    fragments.append(("narration", "", raw))
                    uncertain = True
            continue
        match = _SELECTION.match(line)
        if match:
            marker, number, text = match.groups()
            markers.append((len(fragments), bool(number)))
            fragments.append(("choice" if number else "speech", "", text.lstrip(" \t")))
            commands.append(raw)
            continue
        # Two real source lines omit '#'. Preserve them as stage instructions
        # and request review rather than silently inventing spoken Korean.
        if lower in ("wait", "all") and ";" in line:
            commands.append(raw)
            uncertain = True
        else:
            fragments.append(("narration", "", raw))
            uncertain = True
    if len(markers) > 1:
        for fragment_index, _ in markers:
            _, speaker, text = fragments[fragment_index]
            fragments[fragment_index] = ("choice", speaker, text)
    kinds = {kind for kind, _, _ in fragments}
    kind = next((candidate for candidate in ("choice", "speech", "narration", "title", "place") if candidate in kinds), "stage")
    speakers = {speaker for _, speaker, _ in fragments}
    speaker = next(iter(speakers)) if kind == "speech" and kinds == {"speech"} and len(speakers) == 1 else ""
    if len(kinds) > 1 or (kind == "speech" and len(speakers) > 1):
        uncertain = True
    if kind == "stage":
        # Some original rows have only Korean controls (or malformed actor
        # syntax), yet retain localized text. Do not promote those strings to
        # speech or invent a Korean delimiter/speaker to match a translation.
        # Rendering can use neutral text for each nonempty localized value.
        for field in ("TextJp", "TextTh", "TextTw", "TextEn"):
            value = row.get(field, "")
            if isinstance(value, str) and value != "":
                uncertain = True
                if len(evidence) < 8:
                    evidence.append(f"{field}: {value[:180]}")
    return {
        "index": index, "kind": kind, "speaker": speaker,
        "text_ko": "\n".join(text for _, _, text in fragments),
        "commands": commands, "selection_group": selection_group,
        "uncertain": bool(uncertain), "evidence": evidence,
    }
