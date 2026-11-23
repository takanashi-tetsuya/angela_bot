"""Native TEI input with explicit XML identities and source-bound evidence.

Only body records become model input. Stand-off data is provenance, including
the complete original LDMD bytes; it is never appended to the narrative view.
"""

from __future__ import annotations

import base64
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
from typing import Any
from xml.parsers import expat

from packages.plugins.memory.src.scenario_tei.enrichment import _check_overlay, _embedded_plan
from packages.plugins.memory.src.scenario_tei.render import NS, TEI_NS, render_group, tag, xml_attr
from packages.plugins.memory.src.scenario_tei.validation import DEFAULT_SCHEMA, _decode_features, _reconstruct, _validate_rng, validate_group
from .option_scope import bind_canonical_teacher_reply_mode


_LANGUAGE = re.compile(r"[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8})*")
def _sha(payload: bytes | str) -> str:
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _xml_locations(payload: bytes) -> dict[str, dict[str, int]]:
    """Original XML line ranges, rather than lines in a reserialization."""
    parser = expat.ParserCreate(namespace_separator="}")
    stack: list[tuple[str | None, int]] = []
    locations: dict[str, dict[str, int]] = {}

    def start(_name, attributes):
        identifier = attributes.get("http://www.w3.org/XML/1998/namespace}id")
        stack.append((identifier, parser.CurrentLineNumber))

    def end(_name):
        identifier, first = stack.pop()
        if identifier:
            locations[identifier] = {"line_start": first, "line_end": parser.CurrentLineNumber}

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.Parse(payload, True)
    return locations


def _line_range(text: str, start: int, end: int) -> dict[str, int]:
    if not 0 <= start <= end <= len(text):
        raise ValueError("Legacy source span is outside the original source")
    return {"line_start": text.count("\n", 0, start) + 1,
            "line_end": text.count("\n", 0, max(start, end - 1)) + 1}


def _parse_span(value: Any, length: int) -> tuple[int, int]:
    if isinstance(value, str) and re.fullmatch(r"[0-9]+:[0-9]+", value):
        first, last = map(int, value.split(":"))
    elif isinstance(value, (list, tuple)) and len(value) == 2 and all(type(part) is int for part in value):
        first, last = value
    else:
        raise ValueError("Legacy source span must contain two Unicode character offsets")
    if not 0 <= first <= last <= length:
        raise ValueError("Legacy source span is outside the original source")
    return first, last


def _content(language):
    children = list(language)
    if len(children) != 1:
        raise ValueError("A parallel language must have exactly one content element")
    outer = children[0]
    if outer.tag == tag("sp"):
        contents = [child for child in outer if child.tag in {tag("p"), tag("list")}]
        if len(contents) != 1 or any(child.tag not in {tag("speaker"), tag("p"), tag("list")} for child in outer):
            raise ValueError("Speech content must contain one paragraph or option list and optional explicit speaker")
        if contents[0].tag == tag("list") and contents[0].get("type") != "branch-options":
            raise ValueError("Attributed option content must retain its branch-options list")
        speakers = outer.findall("tei:speaker", NS)
        if len(speakers) > 1:
            raise ValueError("A record language has multiple speaker labels")
        return contents[0], "".join(speakers[0].itertext()) if speakers else ""
    if outer.tag not in {tag("head"), tag("p"), tag("stage"), tag("list")}:
        raise ValueError("Unsupported TEI record content")
    return outer, ""


def _source_features(root, kind: str) -> dict[str, tuple[str, dict[str, Any]]]:
    result = {}
    for feature in root.findall(f"tei:standOff/tei:fs[@type='{kind}']", NS):
        reference = feature.get("corresp", "").removeprefix("#")
        if reference in result:
            raise ValueError(f"Duplicate stand-off metadata for {reference}")
        result[reference] = (feature.get(xml_attr("id"), ""), _decode_features(feature))
    return result


def _validate_scenario_alignment(root, payload: bytes, schema_path) -> dict[str, Any]:
    if not root.findall("tei:standOff[@type='enrichment']", NS):
        alignment = validate_group(payload, schema_path=schema_path)
        if not alignment["passed"]:
            raise ValueError("; ".join(alignment["errors"]))
        return {}

    plan = _embedded_plan(root)
    rows = _reconstruct(root)
    annotations = []
    for feature in root.findall("tei:standOff/tei:fs[@type='record-annotation']", NS):
        annotation = _decode_features(feature)
        for name in ("commands", "evidence"):
            if name in annotation:
                annotation[name] = json.loads(annotation[name])
        annotations.append(annotation)
    bibliography = root.find("tei:teiHeader/tei:fileDesc/tei:sourceDesc/tei:bibl", NS)
    if bibliography is None or bibliography.find("tei:title", NS) is None:
        raise ValueError("Embedded overlay requires the original source bibliography")
    original_hash = bibliography.find("tei:idno[@type='sha256']", NS)
    baseline = render_group([record for _, record in rows], annotations,
                            source_name=bibliography.find("tei:title", NS).text or "",
                            source_sha256=original_hash.text if original_hash is not None else None)
    # The baseline digest binds exact deterministic source bytes. The existing
    # checker replays every declared patch and rejects all extra edits.
    # Historical evidence paths are declarations, not runtime file permissions.
    _check_overlay(baseline, payload, plan, schema_path)
    return {"alignment_profile": "scenario-tei-embedded-overlay-v1",
            "overlay_baseline_sha256": plan["baseline_group_sha256"],
            "overlay_patch_count": len(plan["patches"]), "overlay_evidence_reverified": False}


def read_tei(
    path: str | Path, *, document_id: str | None = None, validate: bool = True,
    schema_path: str | Path = DEFAULT_SCHEMA, native_tei: bool = True,
) -> dict[str, Any]:
    """Read one TEI document as ordered, explicitly identified parallel records.

    ``index`` retains its source value and may be sparse. Resolve records using
    ``record_by_id`` / ``record_by_index``; never use an index as a list offset.
    ``languages`` contains body text only, with speaker labels separate. Exact
    Native ``record-context`` annotations carry optional source context. Source
    identity and citations use TEI hashes, xml:id values and XML line ranges.
    ``native_tei=False`` is solely for explicit historical archive inspection.
    """
    from lxml import etree

    if type(native_tei) is not bool:
        raise ValueError("native_tei must be a boolean")
    path = Path(path)
    payload = path.read_bytes()
    parser = etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True, remove_blank_text=False)
    root = etree.fromstring(payload, parser)
    if root.getroottree().docinfo.doctype:
        raise ValueError("TEI source must not contain a DTD")
    if root.tag != tag("TEI"):
        raise ValueError("Read one TEI document at a time, not a teiCorpus or non-TEI XML")
    if native_tei and root.findall("tei:standOff/tei:fs[@type='legacy-document']", NS) + root.findall("tei:standOff/tei:fs[@type='legacy-record']", NS):
        raise ValueError("Native TEI runtime rejects legacy provenance; migrate the existing TEI offline first")
    identifiers = [item.get(xml_attr("id")) for item in root.iter() if item.get(xml_attr("id"))]
    if len(identifiers) != len(set(identifiers)):
        raise ValueError("TEI xml:id values must be unique")
    if validate:
        valid, errors = _validate_rng(root, str(Path(schema_path).resolve()))
        if not valid:
            raise ValueError("Invalid TEI P5: " + "; ".join(errors))
    locations = _xml_locations(payload)
    legacy_documents = root.findall("tei:standOff/tei:fs[@type='legacy-document']", NS)
    if len(legacy_documents) > 1:
        raise ValueError("TEI contains multiple legacy-document provenance records")
    legacy = _decode_features(legacy_documents[0]) if legacy_documents else {}
    legacy_records = _source_features(root, "legacy-record")
    source_records = _source_features(root, "source-record")
    record_contexts = _source_features(root, "record-context")
    alignment_metadata = {}
    if validate and source_records:
        try:
            alignment_metadata = _validate_scenario_alignment(root, payload, schema_path)
        except (ValueError, KeyError, TypeError, IndexError) as error:
            raise ValueError("Scenario TEI source alignment failed: " + str(error)) from error
    source = {"tei_path": str(path.resolve()), "tei_sha256": _sha(payload),
              "schema_validated": bool(validate), "schema_path": str(Path(schema_path).resolve())}
    source.update(alignment_metadata)
    if native_tei:
        source["input_profile"] = "tei-p5-native-v1"
    if legacy:
        raw_bytes = base64.b64decode(legacy["source_bytes_base64"], validate=True)
        if _sha(raw_bytes) != legacy["source_sha256"] or _sha(legacy["source_text"]) != legacy["source_text_sha256"]:
            raise ValueError("Legacy source provenance hash does not match its exact preserved content")
        source.update(legacy_path=legacy["source_path"], legacy_sha256=legacy["source_sha256"],
                      legacy_text_sha256=legacy["source_text_sha256"],
                      legacy_source_text=legacy["source_text"], legacy_source_bytes_base64=legacy["source_bytes_base64"],
                      normalization=legacy["normalization"])
    original = root.find("tei:teiHeader/tei:fileDesc/tei:sourceDesc/tei:bibl/tei:idno[@type='sha256']", NS)
    if original is not None:
        source["original_source_sha256"] = original.text or ""
    document_id = document_id or legacy.get("document_id") or root.get(xml_attr("id")) or path.stem
    if not isinstance(document_id, str) or not document_id.strip():
        raise ValueError("document_id must be nonempty text")
    records, by_id, by_index = [], {}, {}
    body = root.find("tei:text/tei:body", NS)
    if body is None:
        raise ValueError("TEI has no text/body")
    for section in body.findall(".//tei:div[@type='record']", NS):
        identifier = section.get(xml_attr("id"), "")
        number = section.get("n", "")
        if not identifier or not re.fullmatch(r"[0-9]+", number):
            raise ValueError("Every body record needs an xml:id and nonnegative integer n")
        index = int(number)
        if identifier in by_id or str(index) in by_index:
            raise ValueError("Body record IDs and indices must be unique")
        row: dict[str, Any] = {"id": identifier, "index": index, "kind": section.get("subtype", "narration"),
                               "speaker": "", "speakers": {}, "languages": {}, "evidence": {},
                               "metadata": {}, "source_fields": {}}
        context_id, context = record_contexts.get(identifier, ("", {}))
        if context:
            if (set(context) != {"record_index", "metadata_json"}
                    or type(context["record_index"]) is not int or context["record_index"] != index):
                raise ValueError("Native record context must match its TEI record index")
            if not isinstance(context["metadata_json"], str):
                raise ValueError("Native record context metadata_json must be a string")
            metadata = json.loads(context["metadata_json"])
            if not isinstance(metadata, dict) or not all(isinstance(key, str) for key in metadata):
                raise ValueError("Native record context metadata must be a JSON object")
            forbidden = {"source_format", "source_span", "source_span_basis", "source_sha256", "ldmd_language_spans", "dmd_language_spans", "legacy_record_span", "raw_text", "normalized_languages_json"}
            if forbidden.intersection(metadata):
                raise ValueError("Native record context cannot contain legacy-format coordinates")
            row["metadata"].update(metadata)
            if section.get("corresp") != "#" + context_id:
                raise ValueError("Native body record must reference its exact context annotation")
        raw_id, fields = source_records.get(identifier, ("", {}))
        if fields:
            if fields.get("sourceIndex") != index:
                raise ValueError("Source metadata index does not match its body record")
            row["source_fields"] = {key: value for key, value in fields.items() if key != "sourceIndex"}
            row["metadata"].update(group_id=fields.get("GroupId"), selection_group=fields.get("SelectionGroup"))
        old_id, old = legacy_records.get(identifier, ("", {}))
        if old:
            if old["record_index"] != index:
                raise ValueError("Legacy record index does not match its body record")
            metadata = json.loads(old["metadata_json"])
            spans = json.loads(old["language_spans_json"])
            normalized = json.loads(old["normalized_languages_json"])
            first, last = _parse_span(old["source_span"], len(source["legacy_source_text"]))
            if old["raw_text"] != source["legacy_source_text"][first:last]:
                raise ValueError("Legacy raw record text does not match its original source span")
            row["metadata"].update(metadata)
            row["metadata"]["legacy_record_span"] = old["source_span"]
            row["speaker"] = old.get("speaker_raw", "")
        else:
            spans = {}
        for language in section.findall("tei:div[@type='language']", NS):
            code = language.get(xml_attr("lang"), "")
            if not _LANGUAGE.fullmatch(code) or code in row["languages"]:
                raise ValueError("Parallel language tags must be explicit, valid, and unique")
            content, speaker = _content(language)
            value = "".join(content.itertext())
            row["languages"][code] = value
            if speaker:
                row["speakers"][code] = speaker
                if not row["speaker"]:
                    row["speaker"] = speaker
            text_id = content.get(xml_attr("id")) or language.get(xml_attr("id"))
            if not text_id:
                raise ValueError("Parallel text needs an explicit XML locator")
            evidence = {"document_id": document_id, "record_id": identifier, "record_index": index,
                        "language": code, "text": value, "text_sha256": _sha(value),
                        "source_hash": source.get("legacy_sha256", source["tei_sha256"]),
                        "tei_sha256": source["tei_sha256"], "tei_xml_id": text_id,
                        "tei_record_xml_id": identifier, "tei_line_range": locations[text_id],
                        "tei_record_line_range": locations[identifier],
                        "source_field": language.get("n", code)}
            # Speaker labels belong to this exact language's source record,
            # not to a generated identity proposal or a different localization.
            # Keep the containing record locator even when <speaker> has no ID.
            evidence.update(speaker_text=speaker, speaker_text_sha256=_sha(speaker))
            speaker_node = language.find("tei:sp/tei:speaker", NS)
            speaker_id = speaker_node.get(xml_attr("id")) if speaker_node is not None else None
            if speaker_id:
                evidence.update(speaker_xml_id=speaker_id, speaker_line_range=locations[speaker_id])
            if fields:
                field = language.get("n", "")
                if field not in fields or not isinstance(fields[field], str):
                    raise ValueError("Parallel language must reference its original source field")
                evidence.update(stand_off_xml_id=raw_id, original_text=fields[field], original_text_sha256=_sha(fields[field]))
            if old:
                raw_text = source["legacy_source_text"]
                first, last = _parse_span(old["source_span"], len(raw_text))
                evidence.update(legacy_sha256=source["legacy_sha256"], legacy_record_span=[first, last],
                                legacy_record_line_range=_line_range(raw_text, first, last), stand_off_xml_id=old_id)
                if code in spans:
                    first, last = _parse_span(spans[code], len(raw_text))
                    evidence.update(legacy_language_span=[first, last], legacy_line_range=_line_range(raw_text, first, last),
                                    legacy_quote=raw_text[first:last])
            row["evidence"][code] = evidence
        if old and row["languages"] != normalized:
            raise ValueError("Legacy body languages do not match the preserved parser view")
        if not row["languages"]:
            raise ValueError("A body record needs at least one parallel language")
        bind_canonical_teacher_reply_mode(section, row["metadata"])
        records.append(row)
        by_id[identifier], by_index[str(index)] = row, row
    if not records:
        raise ValueError("TEI body has no explicit records")
    if legacy_records and set(legacy_records) != set(by_id):
        raise ValueError("Legacy stand-off records and body records do not match")
    if source_records and set(source_records) != set(by_id):
        raise ValueError("Original stand-off records and body records do not match")
    if record_contexts and set(record_contexts) != set(by_id):
        raise ValueError("Native context annotations and TEI body records do not match")
    return {"format_version": 1, "document_id": document_id, "source": source, "records": records,
            "record_order": [row["id"] for row in records], "record_by_id": by_id, "record_by_index": by_index}


def lookup_evidence(document: dict[str, Any], record_id: str | int, language: str) -> dict[str, Any]:
    """Return an independent, exact source citation; unknown IDs never disappear."""
    if isinstance(record_id, bool):
        raise ValueError("record_id must be an explicit XML ID or integer source index")
    try:
        row = (document["record_by_index"][str(record_id)] if isinstance(record_id, int)
               else document["record_by_id"][record_id])
        return deepcopy(row["evidence"][language])
    except (KeyError, TypeError) as error:
        raise ValueError(f"Unknown record/language evidence: {record_id!r}/{language!r}") from error
