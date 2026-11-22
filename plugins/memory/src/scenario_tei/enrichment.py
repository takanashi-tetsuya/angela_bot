"""Explicit, reversible group overlays without changing source preservation.

This module does not discover identities, translate text, or choose a display
policy. A caller supplies an approved plan with exact before/after values and
verifiable text-file evidence. Original source-record and record-annotation
feature structures remain immutable. Existing scenario validators are unchanged.

The baseline group bytes are kept by the caller, never embedded in the TEI.
Only a baseline hash, the approved plan and its evidence are stored in a second
standOff. Retraction returns the verified external baseline byte for byte.
Human-confirmed choice speakers wrap the original option list without changing
its record kind or branch text. A separate human-confirmed teacher-linear
projection makes a sole source option canonical speech, with the original
source and former option structure retained for exact reversal.
"""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Iterable

from .render import LANGUAGES, NS, _text, tag, xml_attr
from .validation import DEFAULT_SCHEMA, _decode_features, _parse, _validate_rng, validate_group
from .teacher_linear import LINEAR_ANA, TEACHER_NAMES, clean_single_option, require_single_option
from .teacher_fragments import source_fragment_count, validate_fragment_join


PLAN_FORMAT = "scenario-tei-enrichment-plan-v1"
OPERATIONS = frozenset({"speaker-display", "choice-speaker", "narration-speaker", "actor-annotation", "line-supplement", "teacher-linear", "teacher-fragment-linear"})
_LINEAR_OPERATIONS = frozenset({"teacher-linear", "teacher-fragment-linear"})
_LANGUAGES = frozenset(language for language, _, _ in LANGUAGES)
_HEX = re.compile(r"[0-9a-f]{64}")
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*")
_NAME_LANGUAGE = re.compile(r"[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8})*")
_PLAN_FIELDS = {"format", "group_id", "baseline_group_sha256", "patches"}
_PATCH_FIELDS = {"id", "operation", "record_id", "language", "before", "after", "decision", "evidence"}
_EVIDENCE_FIELDS = {"path", "sha256", "line_start", "line_end", "quote"}
_CHOICE_SOURCE_MARKER = re.compile(r"(?m)^[ \t]*\[(?:s|ns)[0-9]*[ \t]*\]")


class EnrichmentError(ValueError):
    """The overlay could not be verified; no partial output is returned."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise EnrichmentError(message)


def _json(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as error:
        raise EnrichmentError("Plan values must be finite JSON values") from error


def _digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _bytes(value: bytes, name: str) -> bytes:
    _require(type(value) is bytes and bool(value), f"{name} must be nonempty bytes")
    return value


def _validate_plan(plan: dict[str, Any]) -> dict[str, Any]:
    _require(type(plan) is dict and set(plan) == _PLAN_FIELDS, "Plan fields are missing or unexpected")
    # Copy through JSON so caller mutations cannot change a plan during a run.
    plan = json.loads(_json(plan))
    _require(plan["format"] == PLAN_FORMAT, "Unsupported enrichment plan format")
    _require(type(plan["group_id"]) is int and plan["group_id"] >= 0, "group_id must be a nonnegative integer")
    _require(isinstance(plan["baseline_group_sha256"], str) and bool(_HEX.fullmatch(plan["baseline_group_sha256"])), "Invalid baseline group SHA-256")
    _require(type(plan["patches"]) is list and bool(plan["patches"]), "Plan must contain approved patches")
    identifiers, targets = set(), set()
    for patch in plan["patches"]:
        _require(type(patch) is dict, "Every patch must be an object")
        fields = _PATCH_FIELDS | ({"after_xml_lang"} if patch.get("operation") in {"speaker-display", "choice-speaker", "narration-speaker"} else set())
        _require(set(patch) == fields, "Patch fields are missing or unexpected")
        _require(isinstance(patch["id"], str) and bool(_IDENTIFIER.fullmatch(patch["id"])), "Patch id must be an XML-compatible identifier")
        _require(patch["id"] not in identifiers, "Duplicate patch id")
        identifiers.add(patch["id"])
        _require(isinstance(patch["operation"], str) and patch["operation"] in OPERATIONS, "Unsupported enrichment operation")
        _require(isinstance(patch["record_id"], str) and bool(re.fullmatch(r"r-[0-9]+", patch["record_id"])), "Invalid record_id")
        _require(isinstance(patch["language"], str) and patch["language"] in _LANGUAGES, "Unsupported record language")
        target = patch["operation"], patch["record_id"], patch["language"]
        _require(target not in targets, "Duplicate operation for the same record and language")
        targets.add(target)
        decision = patch["decision"]
        _require(type(decision) is dict and set(decision) == {"status", "basis", "reference"}, "Decision fields are missing or unexpected")
        _require(decision["status"] == "approved", "Every patch requires an approved decision")
        _require(isinstance(decision["basis"], str) and decision["basis"] in {"source-explicit", "human-confirmed"}, "Unsupported decision basis")
        _require(isinstance(decision["reference"], str) and bool(decision["reference"].strip()), "An explicit decision reference is required")
        if patch["operation"] == "actor-annotation":
            _require(patch["before"] is None, "A new actor annotation requires before=null")
            _require(type(patch["after"]) is dict and bool(patch["after"]), "Actor annotation after must be a nonempty JSON object")
        else:
            _require(isinstance(patch["after"], str), "Display after must be a string")
            try:
                _text(patch["after"])
            except ValueError as error:
                raise EnrichmentError("Display text contains a character unavailable in XML 1.0") from error
            if patch["operation"] in {"speaker-display", "choice-speaker", "narration-speaker"}:
                _require(patch["before"] is None or isinstance(patch["before"], str), "Speaker before must be a string or null for an absent speaker")
                _require(bool(patch["after"]), "A supplied speaker name must be nonempty")
                _require(isinstance(patch["after_xml_lang"], str) and bool(_NAME_LANGUAGE.fullmatch(patch["after_xml_lang"])), "Speaker name requires an explicit after_xml_lang")
                if patch["operation"] in {"choice-speaker", "narration-speaker"}:
                    _require(patch["before"] is None and decision["basis"] == "human-confirmed",
                             "Choice/narration speaker requires before=null and human-confirmed approval")
                if patch["operation"] == "narration-speaker":
                    _require(bool(patch["after"].strip()), "Narration speaker name must not be blank")
            else:
                _require(isinstance(patch["before"], str), "Line before must be a string, including an original empty string")
            if patch["operation"] in _LINEAR_OPERATIONS:
                _require(decision["basis"] == "human-confirmed", "Linear teacher policy requires human-confirmed approval")
            else:
                _require(patch["before"] != patch["after"], "Patch must change its target")
        _require(type(patch["evidence"]) is list and bool(patch["evidence"]), "Every patch requires verifiable evidence")
        for evidence in patch["evidence"]:
            _require(type(evidence) is dict and set(evidence) == _EVIDENCE_FIELDS, "Evidence fields are missing or unexpected")
            _require(isinstance(evidence["path"], str) and Path(evidence["path"]).is_absolute(), "Evidence path must be absolute")
            _require(isinstance(evidence["sha256"], str) and bool(_HEX.fullmatch(evidence["sha256"])), "Evidence SHA-256 is required")
            first, last = evidence["line_start"], evidence["line_end"]
            _require(type(first) is int and type(last) is int and 1 <= first <= last, "Invalid evidence line range")
            _require(isinstance(evidence["quote"], str) and bool(evidence["quote"]), "Evidence quote must be nonempty")
    return plan


def _verify_evidence(plan: dict[str, Any], evidence_roots: Iterable[str | Path]) -> None:
    try:
        roots = tuple(Path(path).resolve(strict=True) for path in evidence_roots)
    except OSError as error:
        raise EnrichmentError("An allowed evidence root does not exist") from error
    _require(bool(roots), "At least one allowed evidence root is required")
    files = {}
    for patch in plan["patches"]:
        for evidence in patch["evidence"]:
            try:
                path = Path(evidence["path"]).resolve(strict=True)
                _require(path.is_file() and any(path.is_relative_to(root) for root in roots), "Evidence path is outside the allowed roots or is not a file")
                files.setdefault(path, []).append(evidence)
            except OSError as error:
                raise EnrichmentError(f"Evidence cannot be read as UTF-8 text: {evidence['path']}") from error
    # Hash and collect the cited windows in the same read. This ensures a quote
    # belongs to the bytes whose digest was checked, and avoids re-reading a
    # whole source file for each approved patch that cites it.
    for path, citations in files.items():
        windows = {(citation["line_start"], citation["line_end"]): bytearray() for citation in citations}
        starts = {}
        for interval in windows:
            starts.setdefault(interval[0], []).append(interval)
        active, number, digest = set(), 0, hashlib.sha256()
        try:
            with path.open("rb") as stream:
                for number, line in enumerate(stream, 1):
                    digest.update(line)
                    active.update(starts.get(number, ()))
                    for interval in tuple(active):
                        windows[interval].extend(line)
                        if interval[1] == number:
                            active.remove(interval)
            for citation in citations:
                _require(digest.hexdigest() == citation["sha256"], "Evidence file SHA-256 differs")
                _require(number >= citation["line_end"], "Evidence line range does not exist")
                window = windows[citation["line_start"], citation["line_end"]].decode("utf-8")
                _require(citation["quote"] in window, "Evidence quote is absent from its cited lines")
        except (OSError, UnicodeError) as error:
            raise EnrichmentError(f"Evidence cannot be read as UTF-8 text: {path}") from error


def _read_root(payload):
    from lxml import etree

    try:
        return _parse(payload)
    except (etree.XMLSyntaxError, ValueError) as error:
        raise EnrichmentError("Invalid or prohibited group XML") from error


def _baseline(baseline: bytes, plan: dict[str, Any], schema_path: str | Path):
    _bytes(baseline, "baseline")
    _require(_digest(baseline) == plan["baseline_group_sha256"], "Baseline group SHA-256 differs; plan is stale")
    root = _read_root(baseline)
    _require(not root.findall("tei:standOff[@type='enrichment']", NS), "Baseline already has an enrichment overlay")
    report = validate_group(baseline, schema_path=schema_path)
    _require(report["passed"], "Original baseline contract failed: " + "; ".join(report["errors"]))
    groups = root.findall("tei:text/tei:body/tei:div[@type='group']", NS)
    _require(len(groups) == 1 and groups[0].get("n") == str(plan["group_id"]), "Plan GroupId differs from baseline")
    return root, report


def _target(root, patch):
    records = root.xpath(".//tei:div[@type='record' and @xml:id=$identifier]", namespaces=NS, identifier=patch["record_id"])
    _require(len(records) == 1, "Patch record is missing or duplicated")
    variants = records[0].xpath("tei:div[@type='language' and @xml:lang=$language]", namespaces=NS, language=patch["language"])
    _require(len(variants) == 1, "Patch language variant is missing or duplicated")
    return variants[0]


def _apply_patches(root, plan):
    from lxml import etree

    choice_sources = None
    choice_annotations = None
    linear_sources = None
    linear_records = {}
    linear_operations = {}
    linear_started = set()
    narration_records = {}
    narration_annotations = None
    for patch in plan["patches"]:
        if patch["operation"] == "narration-speaker":
            narration_records.setdefault(patch["record_id"], set()).add(patch["language"])
    _require(all(languages == _LANGUAGES for languages in narration_records.values()),
             "Narration speaker must cover all five parallel languages")
    _require(all(patch["operation"] in {"narration-speaker", "actor-annotation"}
                 for patch in plan["patches"] if patch["record_id"] in narration_records),
             "Narration speaker cannot coexist with other body/display operations for its record")
    for identifier in narration_records:
        records = root.xpath(".//tei:div[@type='record' and @xml:id=$identifier]", namespaces=NS, identifier=identifier)
        _require(len(records) == 1, "Narration speaker record identity differs")
        variants = records[0].findall("tei:div[@type='language']", NS)
        _require(len(variants) == len(_LANGUAGES) and {variant.get(xml_attr("lang")) for variant in variants} == _LANGUAGES,
                 "Narration speaker requires exactly the original five language variants")
    for patch in plan["patches"]:
        if patch["operation"] in _LINEAR_OPERATIONS:
            linear_started.add(patch["record_id"])
            linear_records.setdefault(patch["record_id"], set()).add(patch["language"])
            linear_operations.setdefault(patch["record_id"], set()).add(patch["operation"])
        else:
            _require(patch["record_id"] not in linear_started,
                     "Linear teacher projection must follow all existing display patches for its record")
    _require(all(languages == _LANGUAGES for languages in linear_records.values()),
             "Linear teacher reply must cover all five parallel languages")
    _require(all(len(operations) == 1 for operations in linear_operations.values()),
             "A teacher record cannot mix single-option and fragment linear policies")
    for patch in plan["patches"]:
        variant = _target(root, patch)
        operation = patch["operation"]
        if operation == "actor-annotation":
            continue
        if operation == "narration-speaker":
            if narration_annotations is None:
                narration_annotations = {feature.get("corresp", "").removeprefix("#"): _decode_features(feature)
                                         for feature in root.findall("tei:standOff/tei:fs[@type='record-annotation']", NS)}
            annotation = narration_annotations.get(patch["record_id"], {})
            _require(variant.getparent().get("subtype") == "narration"
                     and annotation.get("kind") == "narration" and not annotation.get("speaker"),
                     "Narration speaker requires an original unattributed narration record")
            _require(len(variant) == 1 and variant[0].tag == tag("p") and not len(variant[0])
                     and variant[0].get(xml_attr("id")) == f"text-{patch['record_id']}-{patch['language']}",
                     "Narration speaker can only wrap the original plain paragraph")
            paragraph = variant[0]
            variant.remove(paragraph)
            speech = etree.SubElement(variant, tag("sp"))
            speaker = etree.SubElement(speech, tag("speaker"))
            speaker.text = patch["after"]
            speaker.set(xml_attr("lang"), patch["after_xml_lang"])
            speech.append(paragraph)
        elif operation == "teacher-fragment-linear":
            if linear_sources is None:
                linear_sources = {feature.get("corresp", "").removeprefix("#"): _decode_features(feature)
                                  for feature in root.findall("tei:standOff/tei:fs[@type='source-record']", NS)}
            source = linear_sources.get(patch["record_id"], {})
            try:
                count = source_fragment_count(source, int(patch["record_id"][2:]))
            except ValueError as error:
                raise EnrichmentError(str(error)) from error
            script_sha = _digest(source["ScriptKr"].encode("utf-8"))
            record_token = re.compile(r"(?<![A-Za-z0-9_-])" + re.escape(patch["record_id"]) + r"(?![A-Za-z0-9_-])")
            script_token = re.compile(r"(?<![0-9a-fA-F])" + script_sha + r"(?![0-9a-fA-F])")
            _require(any(record_token.search(item["quote"]) and script_token.search(item["quote"]) for item in patch["evidence"]),
                     "Teacher fragment policy requires record-bound original ScriptKr SHA-256 evidence")
            _require(variant.getparent().get("subtype") == "choice"
                     and len(variant) == 1 and variant[0].tag == tag("sp"),
                     "Teacher fragments require an attributed original choice record")
            speech = variant[0]
            speakers = speech.findall("tei:speaker", NS)
            contents = speech.findall("tei:list", NS)
            _require(len(speakers) == 1 and not len(speakers[0])
                     and (speakers[0].text or "") == TEACHER_NAMES[patch["language"]]
                     and len(contents) == 1 and len(speech) == 2,
                     "Teacher fragments may only retain the existing teacher speaker")
            old = contents[0]
            _require(old.get("type") == "branch-options" and not old.text and len(old) == count
                     and all(item.tag == tag("item") and not len(item) for item in old),
                     "Teacher fragments require plain ordered list items matching the original source fragment count")
            _require("".join(old.itertext()) == patch["before"], "Teacher fragment before value differs; patch is stale")
            _require(old.get(xml_attr("id")) == f"text-{patch['record_id']}-{patch['language']}",
                     "Teacher fragment text identity differs")
            try:
                validate_fragment_join([(item.text or "") + (item.tail or "") for item in old], patch["after"])
            except ValueError as error:
                raise EnrichmentError(str(error)) from error
            paragraph = etree.Element(tag("p"), {xml_attr("id"): old.get(xml_attr("id"))})
            paragraph.text, paragraph.tail = patch["after"], old.tail
            speech.replace(old, paragraph)
            analysis = speech.get("ana", "").split()
            _require(LINEAR_ANA not in analysis, "Teacher fragment reply is already projected")
            speech.set("ana", " ".join([*analysis, LINEAR_ANA]))
        elif operation == "teacher-linear":
            if linear_sources is None:
                linear_sources = {feature.get("corresp", "").removeprefix("#"): _decode_features(feature)
                                  for feature in root.findall("tei:standOff/tei:fs[@type='source-record']", NS)}
            try:
                require_single_option(linear_sources.get(patch["record_id"], {}), int(patch["record_id"][2:]))
                expected_after = clean_single_option(patch["before"])
            except ValueError as error:
                raise EnrichmentError(str(error)) from error
            _require(patch["after"] == expected_after, "Linear teacher text differs from the source-preserving marker removal")
            _require(len(variant) == 1 and variant[0].tag == tag("sp"), "Linear teacher reply requires attributed speech")
            speech = variant[0]
            speakers = speech.findall("tei:speaker", NS)
            content = [child for child in speech if child.tag in {tag("p"), tag("list")}]
            _require(len(speakers) == 1 and (speakers[0].text or "") == TEACHER_NAMES[patch["language"]]
                     and len(content) == 1 and len(speech) == 2,
                     "Linear reply may only retain the existing teacher speaker")
            old = content[0]
            _require((old.tag == tag("p") and not len(old)) or
                     (old.tag == tag("list") and old.get("type") == "branch-options" and len(old) == 1
                      and old[0].tag == tag("item") and not len(old[0])),
                     "Linear teacher reply cannot collapse a multiple-option list")
            _require("".join(old.itertext()) == patch["before"], "Linear teacher before value differs; patch is stale")
            _require(old.get(xml_attr("id")) == f"text-{patch['record_id']}-{patch['language']}",
                     "Linear teacher text identity differs")
            paragraph = etree.Element(tag("p"), {xml_attr("id"): old.get(xml_attr("id"))})
            paragraph.text, paragraph.tail = patch["after"], old.tail
            speech.replace(old, paragraph)
            analysis = speech.get("ana", "").split()
            _require(LINEAR_ANA not in analysis, "Linear teacher reply is already projected")
            speech.set("ana", " ".join([*analysis, LINEAR_ANA]))
        elif operation == "choice-speaker":
            if choice_sources is None:
                choice_sources = {feature.get("corresp", "").removeprefix("#"): _decode_features(feature)
                                  for feature in root.findall("tei:standOff/tei:fs[@type='source-record']", NS)}
                choice_annotations = {feature.get("corresp", "").removeprefix("#"): _decode_features(feature)
                                      for feature in root.findall("tei:standOff/tei:fs[@type='record-annotation']", NS)}
            identifier = patch["record_id"]
            source = choice_sources.get(identifier, {})
            annotation = choice_annotations.get(identifier, {})
            _require(variant.getparent().get("subtype") == "choice" and annotation.get("kind") == "choice"
                     and isinstance(source.get("ScriptKr"), str)
                     and bool(_CHOICE_SOURCE_MARKER.search(source["ScriptKr"])),
                     "Choice speaker requires an original choice record with literal source option markers")
            _require(len(variant) == 1 and variant[0].tag == tag("list")
                     and variant[0].get("type") == "branch-options",
                     "Choice speaker can only wrap an unchanged branch-options list")
            choices = variant[0]
            variant.remove(choices)
            speech = etree.SubElement(variant, tag("sp"))
            speaker = etree.SubElement(speech, tag("speaker"))
            speaker.text = patch["after"]
            speaker.set(xml_attr("lang"), patch["after_xml_lang"])
            speech.append(choices)
        elif operation == "speaker-display":
            _require(len(variant) == 1 and variant[0].tag == tag("sp"), "Speaker display can only target an existing speech container")
            speakers = variant[0].findall("tei:speaker", NS)
            _require(len(speakers) <= 1 and all(not len(speaker) for speaker in speakers), "Speaker target is duplicated or contains markup")
            actual = (speakers[0].text or "") if speakers else None
            _require(actual == patch["before"], "Speaker before value differs; patch is stale")
            if speakers:
                speaker = speakers[0]
            else:
                speaker = etree.Element(tag("speaker"))
                variant[0].insert(0, speaker)
            speaker.text = patch["after"]
            speaker.set(xml_attr("lang"), patch["after_xml_lang"])
        else:
            identifier = f"text-{patch['record_id']}-{patch['language']}"
            content = variant.xpath(".//*[@xml:id=$identifier]", namespaces=NS, identifier=identifier)
            _require(len(content) == 1 and not len(content[0]) and content[0].tag in {tag("p"), tag("head"), tag("stage")}, "Line supplement requires one existing plain p/head/stage text container")
            _require((content[0].text or "") == patch["before"], "Line before value differs; patch is stale")
            content[0].text = patch["after"]
    for identifier in linear_records:
        records = root.xpath(".//tei:div[@type='record' and @xml:id=$identifier]", namespaces=NS, identifier=identifier)
        _require(len(records) == 1, "Linear teacher record identity differs")
        records[0].set("subtype", "speech")
    for identifier in narration_records:
        records = root.xpath(".//tei:div[@type='record' and @xml:id=$identifier]", namespaces=NS, identifier=identifier)
        _require(len(records) == 1, "Narration speaker record identity differs")
        records[0].set("subtype", "speech")


def _string_feature(parent, name: str, value: str):
    from lxml import etree

    etree.SubElement(etree.SubElement(parent, tag("f"), name=name), tag("string")).text = value


def _append_provenance(root, plan):
    from lxml import etree

    prefix = f"enrichment-group-{plan['group_id']}"
    identifiers = {element.get(xml_attr("id")) for element in root.iter()}
    added = {prefix, prefix + "-manifest", *(prefix + "-" + patch["id"] for patch in plan["patches"])}
    _require(len(added) == len(plan["patches"]) + 2 and not identifiers.intersection(added), "Enrichment XML identifiers collide")
    stand_off = etree.SubElement(root, tag("standOff"), type="enrichment", attrib={xml_attr("id"): prefix})
    manifest = etree.SubElement(stand_off, tag("fs"), type="enrichment-manifest", attrib={xml_attr("id"): prefix + "-manifest"})
    _string_feature(manifest, "format", PLAN_FORMAT)
    _string_feature(manifest, "baseline_group_sha256", plan["baseline_group_sha256"])
    _string_feature(manifest, "plan_json", _json(plan))
    for patch in plan["patches"]:
        feature = etree.SubElement(stand_off, tag("fs"), type="enrichment-patch", n=patch["id"], corresp="#" + patch["record_id"],
                                   attrib={xml_attr("id"): prefix + "-" + patch["id"]})
        _string_feature(feature, "patch_json", _json(patch))


def _serialize(root) -> bytes:
    from lxml import etree

    return etree.tostring(root, encoding="utf-8", xml_declaration=True)


def _canonical(root) -> bytes:
    from lxml import etree

    return etree.tostring(root, method="c14n", with_comments=True)


def _protected(root) -> list[bytes]:
    return [_canonical(fs) for fs in root.findall("tei:standOff/tei:fs", NS)
            if fs.get("type") in {"source-record", "record-annotation"}]


def _expected(root, plan):
    expected = deepcopy(root)
    _apply_patches(expected, plan)
    _append_provenance(expected, plan)
    _require(_protected(expected) == _protected(root), "Original source or annotation features changed")
    return expected


def apply_group_overlay(
    baseline: bytes, plan: dict[str, Any], *, evidence_roots: Iterable[str | Path],
    schema_path: str | Path = DEFAULT_SCHEMA,
) -> bytes:
    """Return a complete enriched group only after all checks have passed.

    Patches do not edit the filesystem. ``before=null`` means an absent speaker;
    ``before=''`` means an existing empty speaker. ``choice-speaker`` requires
    human approval and wraps the original branch-options list. It preserves
    selectable status rather than asserting a selected or completed reply.
    Text supplements supply the complete resulting plain text.
    ``actor-annotation`` only adds provenance.
    ``narration-speaker`` wraps an original plain narration paragraph with a
    human-confirmed speaker in every language without changing its payload.
    ``teacher-linear`` turns exactly one source option into ordinary teacher
    speech in every language, removes UI prefixes and preserves source fields.
    ``teacher-fragment-linear`` separately joins explicitly policy-approved
    multi-part replies with exact ordered payloads and source-bound evidence.
    """
    plan = _validate_plan(plan)
    root, _ = _baseline(baseline, plan, schema_path)
    _verify_evidence(plan, evidence_roots)
    enriched = _expected(root, plan)
    valid, errors = _validate_rng(enriched, str(Path(schema_path).resolve()))
    _require(valid, "Enriched group fails official TEI RelaxNG: " + "; ".join(errors))
    return _serialize(enriched)


def _embedded_plan(root):
    overlays = root.findall("tei:standOff[@type='enrichment']", NS)
    _require(len(overlays) == 1, "Expected exactly one enrichment standOff")
    manifests = overlays[0].findall("tei:fs[@type='enrichment-manifest']", NS)
    _require(len(manifests) == 1, "Expected exactly one enrichment manifest")
    try:
        values = _decode_features(manifests[0])
    except ValueError as error:
        raise EnrichmentError("Malformed enrichment manifest features") from error
    _require(set(values) == {"format", "baseline_group_sha256", "plan_json"}, "Unexpected enrichment manifest fields")
    _require(values["format"] == PLAN_FORMAT and isinstance(values["plan_json"], str), "Unsupported embedded plan")
    try:
        plan = _validate_plan(json.loads(values["plan_json"]))
    except (ValueError, TypeError) as error:
        raise EnrichmentError("Invalid embedded enrichment plan") from error
    _require(values["baseline_group_sha256"] == plan["baseline_group_sha256"], "Embedded baseline hash differs")
    return plan


def _check_overlay(baseline, enriched, plan, schema_path):
    _bytes(enriched, "enriched")
    original, report = _baseline(baseline, plan, schema_path)
    actual = _read_root(enriched)
    embedded = _embedded_plan(actual)
    _require(embedded == plan, "Embedded plan differs from approved sidecar")
    _require(_protected(actual) == _protected(original), "Original source or annotation features changed")
    expected = _expected(original, plan)
    _require(_canonical(actual) == _canonical(expected), "Enriched output contains missing, altered, or unapproved changes")
    valid, errors = _validate_rng(actual, str(Path(schema_path).resolve()))
    _require(valid, "Enriched group fails official TEI RelaxNG: " + "; ".join(errors))
    # Independently remove the overlay and reverse each permitted display edit,
    # then run the unchanged original scenario validator on that restored view.
    restored = deepcopy(actual)
    for overlay in restored.findall("tei:standOff[@type='enrichment']", NS):
        restored.remove(overlay)
    for patch in reversed(plan["patches"]):
        variant = _target(restored, patch)
        if patch["operation"] in _LINEAR_OPERATIONS:
            speech = variant[0]
            original_variant = _target(original, patch)
            base_content = original_variant[0]
            if base_content.tag == tag("sp"):
                base_content = base_content.find("tei:list" if patch["operation"] == "teacher-fragment-linear" else "tei:p", NS)
            restored_content = deepcopy(base_content)
            if restored_content.tag == tag("p"):
                restored_content.text = patch["before"]
            speech.replace(speech.find("tei:p", NS), restored_content)
            analysis = [value for value in speech.get("ana", "").split() if value != LINEAR_ANA]
            if analysis:
                speech.set("ana", " ".join(analysis))
            else:
                speech.attrib.pop("ana", None)
            variant.getparent().set("subtype", original_variant.getparent().get("subtype"))
        elif patch["operation"] == "narration-speaker":
            speech = variant[0]
            paragraph = speech.find("tei:p", NS)
            speech.remove(paragraph)
            variant.replace(speech, paragraph)
            variant.getparent().set("subtype", _target(original, patch).getparent().get("subtype"))
        elif patch["operation"] == "choice-speaker":
            speech = variant[0]
            choices = speech.find("tei:list", NS)
            speech.remove(choices)
            variant.replace(speech, choices)
        elif patch["operation"] == "speaker-display":
            speech = variant[0]
            speaker = speech.find("tei:speaker", NS)
            if patch["before"] is None:
                speech.remove(speaker)
            else:
                original_speaker = _target(original, patch)[0].find("tei:speaker", NS)
                speech.replace(speaker, deepcopy(original_speaker))
        elif patch["operation"] == "line-supplement":
            content = variant.xpath(".//*[@xml:id=$identifier]", namespaces=NS,
                                    identifier=f"text-{patch['record_id']}-{patch['language']}")[0]
            content.text = patch["before"]
    restored_report = validate_group(_serialize(restored), schema_path=schema_path)
    _require(restored_report["passed"], "Restored overlay violates original validator contract: " + "; ".join(restored_report["errors"]))
    return report, restored_report


def validate_group_overlay(
    baseline: bytes, enriched: bytes, plan: dict[str, Any], *, evidence_roots: Iterable[str | Path],
    schema_path: str | Path = DEFAULT_SCHEMA,
) -> dict[str, Any]:
    """Validate approved differences, immutable source data and real evidence.

    Invalid input raises ``EnrichmentError`` (or the original unavailable-schema
    RuntimeError). Successful reports distinguish enriched RNG validation from
    unchanged original-contract validation after the overlay is reversed.
    """
    plan = _validate_plan(plan)
    _verify_evidence(plan, evidence_roots)
    baseline_report, restored_report = _check_overlay(baseline, enriched, plan, schema_path)
    return {"passed": True, "schema_valid": True, "source_features_unchanged": True,
            "original_annotations_unchanged": True, "approved_patch_count": len(plan["patches"]),
            "baseline_group_sha256": _digest(baseline), "enriched_group_sha256": _digest(enriched),
            "baseline_validation": baseline_report, "restored_original_validation": restored_report}


def revert_group_overlay(
    enriched: bytes, baseline: bytes, *, schema_path: str | Path = DEFAULT_SCHEMA,
) -> bytes:
    """Verify the overlay and external baseline, then return exact baseline bytes.

    Retraction intentionally does not require external evidence files to remain
    available. It verifies the stored plan, all allowed changes, original source
    preservation and both TEI forms before returning the independently hashed
    backup. It never mutates the backup or enriched input.
    """
    _bytes(enriched, "enriched")
    plan = _embedded_plan(_read_root(enriched))
    _check_overlay(baseline, enriched, plan, schema_path)
    return baseline
