"""Deterministic, lossless TEI P5 rendering of one scenario GroupId.

Mechanical script parsing classifies records without authoring source strings.
Readable Korean may omit controls, while stand-off feature structures preserve
the complete original ScriptKr and every other JSON field with its type.
"""

from __future__ import annotations

import json
import re
from typing import Any
import xml.etree.ElementTree as ET


TEI_NS = "http://www.tei-c.org/ns/1.0"
XML_NS = "http://www.w3.org/XML/1998/namespace"
NS = {"tei": TEI_NS}
SOURCE_FIELDS = ("GroupId", "SelectionGroup", "BGMId", "Transition", "BGName", "BGEffect",
                 "ScriptKr", "TextJp", "TextTh", "TextTw", "TextEn", "VoiceId", "TeenMode")
TEXT_FIELDS = {"ScriptKr", "TextJp", "TextTh", "TextTw", "TextEn"}
LANGUAGES = (("ko", "ScriptKr", "Korean"), ("ja", "TextJp", "Japanese"),
             ("th", "TextTh", "Thai"), ("zh-Hant", "TextTw", "Traditional Chinese"), ("en", "TextEn", "English"))
ANNOTATION_FIELDS = {"index", "kind", "speaker", "text_ko", "commands", "selection_group"}
OPTIONAL_ANNOTATION_FIELDS = {"uncertain", "evidence"}
KINDS = {"title", "place", "speech", "narration", "choice", "stage"}
_INVALID_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_OPTION_MARKERS = re.compile(r"\[(?:ns|s)[0-9]+\]")
ET.register_namespace("", TEI_NS)


def tag(name: str) -> str:
    return f"{{{TEI_NS}}}{name}"


def xml_attr(name: str) -> str:
    return f"{{{XML_NS}}}{name}"


def _text(value: str) -> str:
    if not isinstance(value, str) or _INVALID_XML.search(value):
        raise ValueError("Text contains a character unavailable in XML 1.0; it must not be silently deleted")
    return value


def validate_record(record: dict[str, Any]) -> None:
    if not isinstance(record, dict) or set(record) != set(SOURCE_FIELDS):
        raise ValueError("Every source record must contain exactly the original 13 fields")
    for name in SOURCE_FIELDS:
        expected = str if name in TEXT_FIELDS else bool if name == "TeenMode" else int
        if type(record[name]) is not expected:
            raise ValueError(f"Source field {name} must have type {expected.__name__}")
        if expected is str:
            _text(record[name])


def validate_annotation(annotation: dict[str, Any], record: dict[str, Any]) -> None:
    if not isinstance(annotation, dict) or not ANNOTATION_FIELDS <= set(annotation) or set(annotation) - ANNOTATION_FIELDS - OPTIONAL_ANNOTATION_FIELDS:
        raise ValueError("Annotation fields must be index, kind, speaker, text_ko, commands, selection_group")
    if type(annotation["index"]) is not int or annotation["index"] < 0:
        raise ValueError("Annotation index must be a nonnegative global source index")
    if annotation["kind"] not in KINDS:
        raise ValueError("Unknown record kind")
    _text(annotation["speaker"])
    _text(annotation["text_ko"])
    if annotation["speaker"] and annotation["speaker"] not in record["ScriptKr"]:
        raise ValueError("A speaker must be explicit in ScriptKr; translations cannot supply a guessed speaker")
    commands = annotation["commands"]
    if not isinstance(commands, list) or any(not isinstance(command, str) for command in commands):
        raise ValueError("Annotation commands must be a list of strings")
    for command in commands:
        _text(command)
    if "uncertain" in annotation and type(annotation["uncertain"]) is not bool:
        raise ValueError("Annotation uncertain must be boolean")
    if "evidence" in annotation and (not isinstance(annotation["evidence"], list) or any(not isinstance(item, str) for item in annotation["evidence"])):
        raise ValueError("Annotation evidence must be a list of source syntax strings")
    if type(annotation["selection_group"]) is not int or annotation["selection_group"] != record["SelectionGroup"]:
        raise ValueError("Annotation selection_group must retain the original SelectionGroup")


def _element(parent: ET.Element, local_name: str, text: str | None = None, **attributes: str) -> ET.Element:
    element = ET.SubElement(parent, tag(local_name), attributes)
    if text is not None:
        element.text = _text(text)
    return element


def _feature(parent: ET.Element, name: str, value: Any) -> None:
    feature = _element(parent, "f", name=name)
    if type(value) is bool:
        _element(feature, "binary", value="true" if value else "false")
    elif type(value) is int:
        _element(feature, "numeric", value=str(value))
    elif isinstance(value, str):
        _element(feature, "string", value)
    else:
        raise ValueError(f"Unsupported feature value type for {name}")


def _choice_parts(value: str, original: str) -> list[tuple[str, str]]:
    """Split explicit option markers/parallel option lines without losing text."""
    markers = list(_OPTION_MARKERS.finditer(value))
    if len(markers) > 1:
        starts = [0, *(match.start() for match in markers[1:]), len(value)]
        pieces = [value[start:end] for start, end in zip(starts, starts[1:])]
    else:
        lines = value.splitlines(keepends=True)
        original_options = len(_OPTION_MARKERS.findall(original))
        pieces = lines if original_options > 1 and len(lines) == original_options else [value]
    result = []
    for piece in pieces:
        trailing = re.search(r"[\r\n]+$", piece)
        cut = trailing.start() if trailing else len(piece)
        result.append((piece[:cut], piece[cut:]))
    return result


def render_group(
    records: list[dict[str, Any]], annotations: list[dict[str, Any]], *, group_id: int | None = None,
    source_name: str = "scenario_script.json", source_sha256: str | None = None,
) -> bytes:
    """Return one UTF-8 TEI document, retaining source order and five languages.

    ``annotations[index]`` supplies the original global index, not a group-local
    counter. All records must belong to one GroupId. Original JSON scalars are
    in ``standOff/fs[@type='source-record']`` and can be reconstructed exactly.
    Drama options use lists/items, never TEI's editorial ``choice`` element.
    """
    if not records or len(records) != len(annotations):
        raise ValueError("A group needs nonempty records and one annotation per record")
    choice_tails = []
    for record, annotation in zip(records, annotations):
        validate_record(record)
        validate_annotation(annotation, record)
    actual_group = records[0]["GroupId"]
    if group_id is None:
        group_id = actual_group
    if type(group_id) is not int or group_id != actual_group or any(record["GroupId"] != group_id for record in records):
        raise ValueError("A TEI document must contain exactly one matching GroupId")
    indices = [annotation["index"] for annotation in annotations]
    if indices != sorted(set(indices)):
        raise ValueError("Global source indices must be unique and strictly increasing")
    _text(source_name)
    if source_sha256 is not None and not re.fullmatch(r"[0-9a-f]{64}", source_sha256):
        raise ValueError("source_sha256 must be a lowercase SHA-256 hex digest")

    root = ET.Element(tag("TEI"), {xml_attr("id"): f"group-{group_id}"})
    header = _element(root, "teiHeader")
    file_desc = _element(header, "fileDesc")
    title_stmt = _element(file_desc, "titleStmt")
    _element(title_stmt, "title", f"Scenario GroupId {group_id}")
    publication = _element(file_desc, "publicationStmt")
    _element(publication, "p", "Local TEI conversion; source rights remain unchanged.")
    source_desc = _element(file_desc, "sourceDesc")
    bibliography = _element(source_desc, "bibl")
    _element(bibliography, "title", source_name)
    if source_sha256 is not None:
        _element(bibliography, "idno", source_sha256, type="sha256")
    encoding = _element(header, "encodingDesc")
    project = _element(encoding, "projectDesc")
    _element(project, "p", "TEI P5 4.12.0: mechanical script parsing is separate from source text. All 13 original JSON fields are preserved in typed stand-off features; Korean display may omit script controls. Speakers are source-explicit, not inferred from translations. A Korean control-only record does not classify nonempty translated text as a stage direction.")
    profile = _element(header, "profileDesc")
    usage = _element(profile, "langUsage")
    for language, _, label in LANGUAGES:
        _element(usage, "language", label, ident=language)

    text = _element(root, "text")
    body = _element(text, "body")
    group = _element(body, "div", type="group", n=str(group_id))
    stand_off = _element(root, "standOff", type="source-metadata")
    for record, annotation in zip(records, annotations):
        index, kind = annotation["index"], annotation["kind"]
        record_id = f"r-{index}"
        source_id, annotation_id = f"src-{record_id}", f"ann-{record_id}"
        section = _element(group, "div", type="record", subtype=kind, n=str(index),
                           corresp=f"#{source_id}", ana=f"#{annotation_id}")
        section.set(xml_attr("id"), record_id)
        for language, field, _ in LANGUAGES:
            language_div = _element(section, "div", type="language", n=field, corresp=f"#{source_id}")
            language_div.set(xml_attr("id"), f"{record_id}-{language}")
            language_div.set(xml_attr("lang"), language)
            if language != "ko":
                language_div.set("synch", f"#{record_id}-ko")
            value = annotation["text_ko"] if language == "ko" else record[field]
            if kind in {"title", "place"}:
                content = _element(language_div, "head", value, type=kind)
            elif kind == "speech":
                speech = _element(language_div, "sp")
                if annotation["speaker"]:
                    speaker = _element(speech, "speaker", annotation["speaker"])
                    speaker.set(xml_attr("lang"), "ko")
                content = _element(speech, "p", value)
            elif kind == "choice":
                choices = _element(language_div, "list", type="branch-options", n=str(annotation["selection_group"]))
                for number, (option, ending) in enumerate(_choice_parts(value, record["ScriptKr"]), 1):
                    item = _element(choices, "item", option, n=str(number))
                    choice_tails.append((item, ending))
                content = choices
            elif kind == "stage":
                if language != "ko" and value:
                    language_div.set("subtype", "unclassified-text")
                    content = _element(language_div, "p", value)
                else:
                    content = _element(language_div, "stage", value)
            else:
                content = _element(language_div, "p", value)
            content.set(xml_attr("id"), f"text-{record_id}-{language}")

        source_fs = _element(stand_off, "fs", type="source-record", n=str(index), corresp=f"#{record_id}")
        source_fs.set(xml_attr("id"), source_id)
        _feature(source_fs, "sourceIndex", index)
        for field in SOURCE_FIELDS:
            _feature(source_fs, field, record[field])
        annotation_fs = _element(stand_off, "fs", type="record-annotation", n=str(index), corresp=f"#{record_id}")
        annotation_fs.set(xml_attr("id"), annotation_id)
        for field in ("index", "kind", "speaker", "text_ko", "commands", "selection_group", "uncertain", "evidence"):
            if field not in annotation:
                continue
            value = annotation[field]
            if field in {"commands", "evidence"}:
                value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            _feature(annotation_fs, field, value)
    ET.indent(root, space="  ")
    # Choice items carry exact source newlines as tails. Pretty-printing must
    # not introduce whitespace into their reconstructed parallel-language text.
    for item, ending in choice_tails:
        item.tail = ending
    for choices in root.findall(".//tei:list[@type='branch-options']", NS):
        choices.text = None
    # XML 1.0 normalizes literal CR and CRLF on parse. Character references
    # preserve the source's original code points, including in stand-off text.
    return ET.tostring(root, encoding="utf-8", xml_declaration=True).replace(b"\r", b"&#13;")
