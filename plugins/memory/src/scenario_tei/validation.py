"""Actual TEI P5 RelaxNG validation plus lossless source/alignment checks."""

from __future__ import annotations

from functools import lru_cache
from copy import deepcopy
from io import BytesIO
import json
from pathlib import Path
import re
from threading import RLock
from typing import Any

from .render import (ANNOTATION_FIELDS, OPTIONAL_ANNOTATION_FIELDS, LANGUAGES, NS, SOURCE_FIELDS, TEI_NS,
                     TEXT_FIELDS, tag, validate_annotation, validate_record, xml_attr)
from .teacher_linear import LINEAR_ANA


DEFAULT_SCHEMA = Path(__file__).resolve().parents[2] / "schemas/tei_p5/tei_all.rng"
_RNG_LOCK = RLock()


def _canonical_analysis_uri(element, attribute, reference):
    """A registered external analysis URI is not a local XML identifier."""
    return element.tag == tag("sp") and attribute == "ana" and reference == LINEAR_ANA


def _lxml():
    try:
        from lxml import etree
    except ImportError as error:
        raise RuntimeError("Actual TEI RelaxNG validation requires lxml") from error
    return etree


def _bytes(xml: bytes | str | Path) -> bytes:
    if isinstance(xml, bytes):
        return xml
    if isinstance(xml, Path) or (isinstance(xml, str) and not xml.lstrip().startswith("<")):
        return Path(xml).read_bytes()
    if isinstance(xml, str):
        return xml.encode("utf-8")
    raise ValueError("XML must be UTF-8 bytes, XML text, or a file path")


def _parse(xml):
    etree = _lxml()
    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, remove_blank_text=False)
    if isinstance(xml, Path) or (isinstance(xml, str) and not xml.lstrip().startswith("<")):
        root = etree.parse(str(xml), parser).getroot()
    else:
        root = etree.fromstring(_bytes(xml), parser)
    if root.getroottree().docinfo.doctype:
        raise ValueError("Scenario TEI must not contain a DTD")
    return root


@lru_cache(maxsize=4)
def _schema(path: str, content: bytes):
    """Compile the exact immutable bytes that form this cache entry's key."""
    etree = _lxml()
    try:
        document = etree.fromstring(content, etree.XMLParser(resolve_entities=False, no_network=True),
                                    base_url=Path(path).as_uri())
        return etree.RelaxNG(document)
    except (etree.XMLSyntaxError, etree.RelaxNGParseError) as error:
        raise RuntimeError(f"Cannot compile official TEI RelaxNG schema: {error}") from error


def _validate_rng(root, path: str) -> tuple[bool, list[str]]:
    # lru_cache alone permits concurrent initial misses. A shared RelaxNG
    # instance also owns its mutable error_log, so compile, validate, and copy
    # its diagnostic log must belong to the same critical section.
    schema_path = Path(path)
    try:
        content = schema_path.read_bytes()
    except OSError as error:
        raise RuntimeError(f"Official TEI P5 RelaxNG schema is unavailable: {schema_path}") from error
    with _RNG_LOCK:
        # Immutable bytes, rather than the mutable filename or its timestamp,
        # identify the compiler. Compilation never reopens the schema path.
        schema = _schema(path, content)
        valid = schema.validate(root)
        errors = [f"TEI RelaxNG: {entry.message} (line {entry.line})" for entry in list(schema.error_log)[:25]]
        return valid, errors


def _decode_features(fs) -> dict[str, Any]:
    result = {}
    for feature in fs:
        if feature.tag != tag("f") or not feature.get("name") or feature.get("name") in result or len(feature) != 1:
            raise ValueError("Stand-off features must have distinct names and exactly one typed value")
        value = feature[0]
        if len(value):
            raise ValueError("Source feature values cannot contain nested markup")
        if value.tag == tag("string"):
            decoded = value.text or ""
        elif value.tag == tag("numeric"):
            number = value.get("value", "")
            if not re.fullmatch(r"-?[0-9]+", number):
                raise ValueError("Source numeric features must be integers")
            decoded = int(number)
        elif value.tag == tag("binary"):
            binary = value.get("value")
            if binary not in {"true", "false", "1", "0"}:
                raise ValueError("Invalid binary feature value")
            decoded = binary in {"true", "1"}
        else:
            raise ValueError("Unsupported source feature value element")
        result[feature.get("name")] = decoded
    return result


def _reconstruct(root) -> list[tuple[int, dict[str, Any]]]:
    rows = []
    for fs in root.findall("tei:standOff/tei:fs[@type='source-record']", NS):
        values = _decode_features(fs)
        if set(values) != {"sourceIndex", *SOURCE_FIELDS}:
            raise ValueError("Source feature structure must preserve exactly 13 fields and sourceIndex")
        index = values.pop("sourceIndex")
        if type(index) is not int or index < 0:
            raise ValueError("sourceIndex must be a nonnegative integer")
        if fs.get("n") != str(index) or fs.get("corresp") != f"#r-{index}" or fs.get(xml_attr("id")) != f"src-r-{index}":
            raise ValueError("Source feature identity/alignment differs from sourceIndex")
        record = {field: values[field] for field in SOURCE_FIELDS}
        validate_record(record)
        rows.append((index, record))
    return rows


def reconstruct_records(xml: bytes | str | Path) -> list[tuple[int, dict[str, Any]]]:
    """Read original global indices and all 13 typed source fields in order."""
    return _reconstruct(_parse(xml))


def _same(first, second) -> bool:
    if type(first) is not type(second):
        return False
    if isinstance(first, dict):
        return first.keys() == second.keys() and all(_same(first[key], second[key]) for key in first)
    if isinstance(first, list):
        return len(first) == len(second) and all(_same(a, b) for a, b in zip(first, second))
    return first == second


def validate_group(
    xml: bytes | str | Path, records: list[dict[str, Any]] | None = None,
    annotations: list[dict[str, Any]] | None = None, *, schema_path: str | Path = DEFAULT_SCHEMA,
) -> dict[str, Any]:
    """Gate one group using the official RNG and independent source checks.

    ``passed`` is true only if every check passes. Omitted source inputs permit
    internal consistency checks only; ``source_compared`` records that limit.
    A missing compiler/schema raises RuntimeError instead of pretending that a
    schema check took place. Invalid XML or source alignment returns errors.
    """
    errors = []
    result = {"passed": False, "errors": errors, "xml_valid": False, "schema_valid": False,
              "source_compared": records is not None, "record_count": 0, "language_counts": {language: 0 for language, _, _ in LANGUAGES},
              "schema_path": str(Path(schema_path).resolve())}
    etree = _lxml()
    try:
        root = _parse(xml)
    except (etree.XMLSyntaxError, ValueError, OSError) as error:
        errors.append(f"XML parsing failed: {error}")
        return result
    result["xml_valid"] = True
    result["schema_valid"], schema_errors = _validate_rng(root, str(Path(schema_path).resolve()))
    if not result["schema_valid"]:
        errors.extend(schema_errors)
    if root.tag != tag("TEI") or any(isinstance(element.tag, str) and not element.tag.startswith(f"{{{TEI_NS}}}") for element in root.iter()):
        errors.append("Every document element must belong to the TEI namespace")
    ids = [element.get(xml_attr("id")) for element in root.iter() if element.get(xml_attr("id"))]
    if len(ids) != len(set(ids)):
        errors.append("Duplicate xml:id values")
    identifiers = set(ids)
    for element in root.iter():
        for name in ("corresp", "synch", "ana"):
            for reference in element.get(name, "").split():
                if _canonical_analysis_uri(element, name, reference):
                    continue
                if not reference.startswith("#") or reference[1:] not in identifiers:
                    errors.append(f"Unresolved local {name} link: {reference}")
    try:
        restored = _reconstruct(root)
        indices = [index for index, _ in restored]
        result["record_count"] = len(restored)
        if not restored or indices != sorted(set(indices)):
            errors.append("Source indices must be nonempty, unique, and strictly increasing")
        if records is not None:
            if len(records) != len(restored):
                errors.append("Source record count differs: a record was omitted or duplicated")
            for position, (expected, (_, actual)) in enumerate(zip(records, restored)):
                if not _same(expected, actual):
                    errors.append(f"Source field/type roundtrip mismatch at group position {position}")
        groups = root.findall("tei:text/tei:body/tei:div[@type='group']", NS)
        if len(groups) != 1:
            raise ValueError("The body must contain exactly one GroupId division")
        group = groups[0]
        group_ids = {record["GroupId"] for _, record in restored}
        if len(group_ids) != 1 or group.get("n") != str(next(iter(group_ids))):
            errors.append("Body GroupId does not match all original records")
        sections = group.findall("tei:div[@type='record']", NS)
        if [section.get("n") for section in sections] != [str(index) for index in indices]:
            errors.append("Body record order/count differs from original stand-off source order")
        annotation_fs = root.findall("tei:standOff/tei:fs[@type='record-annotation']", NS)
        restored_annotations = []
        for fs in annotation_fs:
            annotation = _decode_features(fs)
            if not ANNOTATION_FIELDS <= set(annotation) or set(annotation) - ANNOTATION_FIELDS - OPTIONAL_ANNOTATION_FIELDS or not isinstance(annotation["commands"], str):
                raise ValueError("Annotation feature structure has unexpected fields or command encoding")
            annotation["commands"] = json.loads(annotation["commands"])
            if "evidence" in annotation:
                annotation["evidence"] = json.loads(annotation["evidence"])
            if fs.get("n") != str(annotation["index"]) or fs.get("corresp") != f"#r-{annotation['index']}" or fs.get(xml_attr("id")) != f"ann-r-{annotation['index']}":
                raise ValueError("Annotation identity/alignment differs from its global index")
            restored_annotations.append(annotation)
        if [annotation["index"] for annotation in restored_annotations] != indices:
            errors.append("Annotation count/order does not match source indices")
        if annotations is not None and not _same(annotations, restored_annotations):
            errors.append("Annotations or global source indices changed during rendering")
        if annotations is not None and [annotation["index"] for annotation in annotations] != indices:
            errors.append("Expected global source indices were omitted, reordered, or duplicated")
        for (index, record), annotation, section in zip(restored, restored_annotations, sections):
            validate_annotation(annotation, record)
            record_id = f"r-{index}"
            if section.get(xml_attr("id")) != record_id or section.get("subtype") != annotation["kind"]:
                errors.append(f"Record identity/kind mismatch: {index}")
            languages = section.findall("tei:div[@type='language']", NS)
            if len(section) != len(LANGUAGES) or [part.get(xml_attr("lang")) for part in languages] != [language for language, _, _ in LANGUAGES]:
                errors.append(f"Missing, duplicate, or reordered parallel languages: {index}")
            for part, (language, field, _) in zip(languages, LANGUAGES):
                result["language_counts"][language] += 1
                if part.get("corresp") != f"#src-{record_id}" or (language != "ko" and part.get("synch") != f"#{record_id}-ko"):
                    errors.append(f"Parallel alignment link mismatch: {index}/{language}")
                content = part.xpath(f".//*[@xml:id='text-{record_id}-{language}']", namespaces=NS)
                expected = annotation["text_ko"] if language == "ko" else record[field]
                is_options = annotation["kind"] == "choice"
                actual = "".join(content[0].itertext()) if len(content) == 1 else None
                if len(content) != 1 or (not is_options and len(content[0])) or actual != expected:
                    errors.append(f"Verbatim Unicode text changed: {index}/{language}")
                expected_tag = "head" if annotation["kind"] in {"title", "place"} else "p" if annotation["kind"] in {"speech", "narration"} else "list" if is_options else "stage"
                if annotation["kind"] == "stage" and language != "ko" and expected:
                    expected_tag = "p"
                    if part.get("subtype") != "unclassified-text":
                        errors.append(f"Nonempty translation of Korean controls must remain unclassified: {index}/{language}")
                if len(part) != 1 or len(content) != 1 or content[0].tag != tag(expected_tag):
                    errors.append(f"Content structure does not match record kind: {index}/{language}")
                elif is_options and (content[0].get("type") != "branch-options" or not len(content[0]) or any(item.tag != tag("item") or len(item) for item in content[0])):
                    errors.append(f"Plot options must be plain TEI list items: {index}/{language}")
                elif annotation["kind"] == "speech":
                    speech_children = [child.tag for child in part[0]]
                    expected_children = [tag("speaker"), tag("p")] if annotation["speaker"] else [tag("p")]
                    if part[0].tag != tag("sp") or speech_children != expected_children:
                        errors.append(f"Speech structure changed: {index}/{language}")
                if part.findall(".//tei:choice", NS):
                    errors.append("Plot alternatives must not use the editorial TEI choice element")
                speakers = part.findall(".//tei:speaker", NS)
                expected_speakers = [annotation["speaker"]] if annotation["kind"] == "speech" and annotation["speaker"] else []
                if [(speaker.text or "") for speaker in speakers] != expected_speakers:
                    errors.append(f"Speaker changed or was inferred: {index}/{language}")
        if any(count != len(restored) for count in result["language_counts"].values()):
            errors.append("Each original record must retain exactly five language representations")
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as error:
        errors.append(f"Source reconstruction/alignment failed: {error}")
    result["passed"] = not errors
    return result


def _validate_corpus_dom(
    xml: bytes | str | Path, *, schema_path: str | Path = DEFAULT_SCHEMA,
    expected_group_ids=None, expected_record_indices=None,
) -> dict[str, Any]:
    """Validate the *complete* flat scenario teiCorpus against official RNG.

    This performs genuine whole-document RelaxNG validation, including the
    corpus wrapper/header, and checks globally unique IDs and source indices.
    It requires a complete lxml DOM and therefore substantial RAM for a large
    corpus. It is not streaming and never substitutes member-only validation
    for whole-corpus schema validation. Source Unicode/value equality is gated
    separately by ``validate_group`` with original records and annotations.
    """
    errors = []
    result = {"passed": False, "errors": errors, "xml_valid": False, "schema_valid": False,
              "validation_mode": "complete_corpus_relaxng_dom", "source_compared": False,
              "validation_scope": "whole_document", "whole_document_rng_validated": False,
              "group_count": 0, "record_count": 0, "schema_path": str(Path(schema_path).resolve())}
    etree = _lxml()
    try:
        root = _parse(xml)
    except (etree.XMLSyntaxError, ValueError, OSError) as error:
        errors.append(f"Corpus XML parsing failed: {error}")
        return result
    result["xml_valid"] = True
    result["schema_valid"], schema_errors = _validate_rng(root, str(Path(schema_path).resolve()))
    result["whole_document_rng_validated"] = True
    if not result["schema_valid"]:
        errors.extend(schema_errors)
    if root.tag != tag("teiCorpus"):
        errors.append("Expected a complete TEI teiCorpus root")
    members = root.findall("tei:TEI", NS)
    result["group_count"] = len(members)
    if not members or root.findall("tei:teiCorpus", NS):
        errors.append("Scenario corpus must contain direct TEI group members, not nested corpora")
    identifiers, seen_indices, group_ids = set(), set(), []
    for element in root.iter():
        if isinstance(element.tag, str) and not element.tag.startswith(f"{{{TEI_NS}}}"):
            errors.append("Every corpus element must belong to the TEI namespace")
        identifier = element.get(xml_attr("id"))
        if identifier:
            if identifier in identifiers:
                errors.append(f"Duplicate corpus xml:id: {identifier}")
            identifiers.add(identifier)
    for member in members:
        try:
            rows = _reconstruct(member)
            indices = [index for index, _ in rows]
            if not rows or indices != sorted(set(indices)):
                raise ValueError("Each member needs unique, increasing source indices")
            groups = member.findall("tei:text/tei:body/tei:div[@type='group']", NS)
            ids = {record["GroupId"] for _, record in rows}
            if len(groups) != 1 or len(ids) != 1 or groups[0].get("n") != str(next(iter(ids))):
                raise ValueError("Each corpus member must represent one matching source GroupId")
            group_ids.append(next(iter(ids)))
            if seen_indices.intersection(indices):
                errors.append("A global source record index occurs in more than one corpus member")
            seen_indices.update(indices)
            result["record_count"] += len(rows)
        except (ValueError, KeyError, TypeError) as error:
            errors.append(f"Corpus member reconstruction failed: {error}")
    if len(group_ids) != len(set(group_ids)):
        errors.append("A GroupId occurs in more than one corpus member")
    if expected_group_ids is not None and group_ids != list(expected_group_ids):
        errors.append("Corpus GroupId sequence differs from the expected complete source")
    if expected_record_indices is not None:
        expected = list(expected_record_indices)
        if len(expected) != len(set(expected)) or seen_indices != set(expected) or result["record_count"] != len(expected):
            errors.append("Corpus source indices contain omissions, duplicates, or unexpected records")
    for element in root.iter():
        for name in ("corresp", "synch", "ana"):
            for reference in element.get(name, "").split():
                if _canonical_analysis_uri(element, name, reference):
                    continue
                if not reference.startswith("#") or reference[1:] not in identifiers:
                    errors.append(f"Unresolved corpus {name} link: {reference}")
    result["passed"] = not errors
    return result


def _wrapper_template(root, header):
    """Test the actual corpus root/header using a minimal valid TEI member."""
    etree = _lxml()
    template = etree.Element(root.tag, dict(root.attrib), nsmap=root.nsmap)
    if header is not None:
        template.append(deepcopy(header))
    member = etree.SubElement(template, tag("TEI"))
    metadata = etree.SubElement(member, tag("teiHeader"))
    description = etree.SubElement(metadata, tag("fileDesc"))
    titles = etree.SubElement(description, tag("titleStmt"))
    etree.SubElement(titles, tag("title")).text = "Structural validation placeholder"
    for name in ("publicationStmt", "sourceDesc"):
        etree.SubElement(etree.SubElement(description, tag(name)), tag("p")).text = "Validation template only."
    etree.SubElement(etree.SubElement(etree.SubElement(member, tag("text")), tag("body")), tag("p"))
    return template


def _validate_corpus_stream(xml, *, schema_path, expected_group_ids, expected_record_indices):
    etree = _lxml()
    errors = []
    result = {"passed": False, "errors": errors, "xml_valid": False, "schema_valid": None,
              "validation_mode": "streamed_members", "validation_scope": "wrapper_template_and_individual_TEI_members",
              "whole_document_rng_validated": False, "wrapper_schema_valid": False,
              "member_schema_valid": True, "source_compared": False, "group_count": 0, "record_count": 0,
              "schema_path": str(Path(schema_path).resolve()),
              "limitation": "The complete corpus DOM is not RelaxNG-validated. The actual wrapper/header template and every complete TEI member are RNG-validated; global IDs, references, and coverage are checked while streaming."}
    identifiers, unresolved, indices_seen, group_ids = set(), set(), set(), []
    root, header, header_count = None, None, 0
    source = open(xml, "rb") if isinstance(xml, Path) or (isinstance(xml, str) and not xml.lstrip().startswith("<")) else BytesIO(_bytes(xml))
    try:
        for event, element in etree.iterparse(source, events=("start", "end"), resolve_entities=False,
                                               no_network=True, load_dtd=False, remove_blank_text=False):
            if event == "start":
                if root is None:
                    root = element
                    if root.tag != tag("teiCorpus"):
                        errors.append("Expected a complete TEI teiCorpus root")
                if isinstance(element.tag, str) and not element.tag.startswith(f"{{{TEI_NS}}}"):
                    errors.append("Every corpus element must belong to the TEI namespace")
                identifier = element.get(xml_attr("id"))
                if identifier:
                    if identifier in identifiers:
                        errors.append(f"Duplicate corpus xml:id: {identifier}")
                    identifiers.add(identifier)
                    unresolved.discard(identifier)
                for name in ("corresp", "synch", "ana"):
                    for reference in element.get(name, "").split():
                        if _canonical_analysis_uri(element, name, reference):
                            continue
                        if not reference.startswith("#"):
                            errors.append(f"Corpus {name} must be a local reference: {reference}")
                        elif reference[1:] not in identifiers:
                            unresolved.add(reference[1:])
                continue
            if element.getparent() is root:
                if element.tag == tag("teiHeader"):
                    header_count += 1
                    if header_count != 1 or result["group_count"]:
                        errors.append("Corpus must contain exactly one header before its members")
                    if header is None:
                        header = deepcopy(element)
                elif element.tag == tag("TEI"):
                    result["group_count"] += 1
                    report = validate_group(etree.tostring(element, encoding="utf-8"), schema_path=schema_path)
                    result["member_schema_valid"] &= report["schema_valid"]
                    errors.extend(f"Corpus member {result['group_count']}: {error}" for error in report["errors"])
                    try:
                        rows = _reconstruct(element)
                        indices = [index for index, _ in rows]
                        group_values = {record["GroupId"] for _, record in rows}
                        if len(group_values) != 1:
                            raise ValueError("Member has no single source GroupId")
                        group_ids.append(next(iter(group_values)))
                        if indices_seen.intersection(indices):
                            errors.append("A global source record index occurs in more than one corpus member")
                        indices_seen.update(indices)
                        result["record_count"] += len(rows)
                    except (ValueError, KeyError, TypeError) as error:
                        errors.append(f"Corpus member reconstruction failed: {error}")
                else:
                    errors.append("Flat scenario corpus may contain only its header and direct TEI group members")
                root.remove(element)
                element.clear()
        result["xml_valid"] = True
        if root is None:
            raise ValueError("Empty corpus XML")
        if root.getroottree().docinfo.doctype:
            errors.append("Scenario corpus must not contain a DTD")
        result["wrapper_schema_valid"], wrapper_errors = _validate_rng(_wrapper_template(root, header), str(Path(schema_path).resolve()))
        if not result["wrapper_schema_valid"]:
            errors.extend(f"Corpus wrapper template: {error}" for error in wrapper_errors)
    except (etree.XMLSyntaxError, ValueError, OSError) as error:
        errors.append(f"Corpus streaming XML parsing failed: {error}")
    finally:
        source.close()
    if header_count != 1 or result["group_count"] < 1:
        errors.append("Corpus requires one header and at least one direct TEI member")
        result["member_schema_valid"] &= result["group_count"] > 0
    if unresolved:
        errors.append(f"Unresolved corpus local references: {sorted(unresolved)[:10]}")
    if len(group_ids) != len(set(group_ids)):
        errors.append("A GroupId occurs in more than one corpus member")
    if expected_group_ids is not None and group_ids != list(expected_group_ids):
        errors.append("Corpus GroupId sequence differs from the expected complete source")
    if expected_record_indices is not None:
        expected = list(expected_record_indices)
        if len(expected) != len(set(expected)) or indices_seen != set(expected) or result["record_count"] != len(expected):
            errors.append("Corpus source indices contain omissions, duplicates, or unexpected records")
    result["passed"] = not errors
    return result


def validate_corpus(
    xml: bytes | str | Path, *, schema_path: str | Path = DEFAULT_SCHEMA,
    expected_group_ids=None, expected_record_indices=None, mode: str = "stream",
) -> dict[str, Any]:
    """Validate a corpus with explicit streaming-versus-whole-document scope.

    ``mode='stream'`` (default) holds at most one TEI member DOM, validates each
    member with official RNG, validates the actual corpus root/header through a
    wrapper template, and checks global IDs/references/coverage. Its report
    explicitly does not claim whole-document RelaxNG validation. ``mode='dom'``
    performs that complete-document check with substantially higher RAM usage.
    Neither mode substitutes for source-value equality checks on group files.
    """
    if mode == "dom":
        return _validate_corpus_dom(xml, schema_path=schema_path, expected_group_ids=expected_group_ids,
                                    expected_record_indices=expected_record_indices)
    if mode == "stream":
        return _validate_corpus_stream(xml, schema_path=schema_path, expected_group_ids=expected_group_ids,
                                       expected_record_indices=expected_record_indices)
    raise ValueError("Corpus validation mode must be stream or dom")
