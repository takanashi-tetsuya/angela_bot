"""Turn supplied-TEI model proposals into source-bound two-layer memory.

Structural checks cannot certify semantic faithfulness; MQS review is separate.
No reference profile or assessment enters the model request or materializer.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5
import xml.etree.ElementTree as ET

from packages.plugins.memory.src.sennmem.store import MemoryStore
from .primary_source import PRIMARY_SOURCE_PROFILE, selected_languages, language_codes
from .source import lookup_evidence
from .option_scope import TEACHER_LINEAR_ANA
from .proposal_ops import SourceBindingError, alias_evidence, normalize_proposal

TEI = "{http://www.tei-c.org/ns/1.0}"
ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PROMPT = ROOT / "prompts/tei_stream/core.txt"
DEFAULT_SCHEMA = ROOT / "configs/tei_memory.schema_v6.json"


def model_view(document: dict) -> str:
    """Render the source as Japanese-led natural language, never serialized TEI."""
    from .natural_source import narrative_view
    return narrative_view(document)


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def materialize(payload: dict, document: dict, *, narrative_profile="parallel-language-v1") -> dict:
    """Bind source locators and associations without certifying semantic meaning."""
    from .narrative_policy import JAPANESE_PRIMARY_PROFILE, require_primary_source, validate_narrative_profile
    preferred = narrative_profile == PRIMARY_SOURCE_PROFILE
    chosen = selected_languages(document) if preferred else None
    if not preferred:
        validate_narrative_profile(narrative_profile)
    primary = preferred or narrative_profile == JAPANESE_PRIMARY_PROFILE
    if primary and not preferred:
        require_primary_source(document)
    payload = normalize_proposal(payload, document)
    assessed_weights = None
    if "_association_weights" in payload:
        from .association_weights import apply_weights
        checked_weights = apply_weights(payload, {"weights": payload["_association_weights"]}, document)
        assessed_weights = {(row["stage_id"], row["concept_id"]): row
                            for row in checked_weights["_association_weights"]}
    source = document["source"]
    namespace = source["tei_sha256"]
    source_name = source.get("legacy_path") or source["tei_path"]
    memory = {"format_version": 1, **{key: [] for key in (
        "index_nodes", "exploration_edges", "concepts", "episodes", "associations", "hardlinks")}}
    inventory, citations = [], {}
    indices = [record["index"] for record in document["records"]]
    by_index = {record["index"]: record for record in document["records"]}
    if len(indices) != len(set(indices)):
        raise ValueError("Source contains duplicate record indices")

    def uid(kind, local):
        return str(uuid5(NAMESPACE_URL, json.dumps(["tei-memory-v1", namespace, kind, local])))

    def evidence(rows, *, allowed=None, path="$", context=None):
        def fail(message, code, *, offset=None, row=None):
            detail = {"code": code, "json_path": path if offset is None else f"{path}[{offset}]",
                      "context": context or {}}
            if row is not None:
                detail.update(record=row.get("record"), language=row.get("language"))
            if allowed is not None:
                detail["allowed_records"] = sorted(allowed)
                detail["allowed_record_range"] = {"start_record": min(allowed), "end_record": max(allowed)} if allowed else None
            raise SourceBindingError(message, detail)

        if not isinstance(rows, list) or not rows:
            fail("Every derived entry/link/variant requires evidence", "empty_evidence")
        found, seen = [], set()
        for offset, row in enumerate(rows):
            index, language = row["record"], row["language"]
            if type(index) is not int or index not in by_index:
                fail("Evidence record is missing or outside its stage", "unknown_evidence_record", offset=offset, row=row)
            if allowed is not None and index not in allowed:
                fail("Evidence record is missing or outside its stage", "evidence_outside_stage", offset=offset, row=row)
            if preferred and language not in language_codes(chosen[index]):
                fail("Evidence must use the selected record language", "non_primary_evidence_language", offset=offset, row=row)
            key = index, language
            if key in seen:
                fail("Duplicate evidence record/language", "duplicate_evidence", offset=offset, row=row)
            seen.add(key)
            try:
                found.append(lookup_evidence(document, index, language))
            except ValueError:
                fail("Unknown record/language evidence", "unknown_evidence_language", offset=offset, row=row)
        return found

    concepts, model_ids = {}, set()
    for concept_index, concept in enumerate(payload["concepts"]):
        local = concept["id"]
        if local in model_ids:
            raise SourceBindingError("Duplicate concept ID", {"code": "duplicate_concept_id",
                "json_path": f"$.concepts[{concept_index}].id", "concept_id": local})
        model_ids.add(local)
        identifier = uid("concept", local)
        concepts[local] = concept
        memory["concepts"].append({"id": identifier, "name": concept["name"],
            "description": concept["description"], "source": source_name})
        entry = {**deepcopy(concept), "id": identifier, "model_id": local, "output_kind": "concept"}
        citations[identifier] = evidence(concept["evidence"], path=f"$.concepts[{concept_index}].evidence",
                                         context={"kind": "concept", "concept_id": local})
        inventory.append(entry)
        abstract = uid("index-concept", local)
        memory["index_nodes"].append({"id": abstract, "label": concept["name"],
            "kind": "person" if concept["kind"] == "person" else "action" if concept["kind"] == "action" else "thing",
            "description": concept["description"], "scope": namespace, "source": source_name})
        memory["hardlinks"].append({"id": uid("hardlink-concept", local), "abstract_id": abstract,
                                   "target_kind": "concept", "target_id": identifier})
        citations[abstract] = deepcopy(citations[identifier])
        citations[uid("hardlink-concept", local)] = deepcopy(citations[identifier])
        for alias in dict.fromkeys(concept["aliases"]):
            if alias == concept["name"]:
                continue
            alias_key = json.dumps([local, alias], ensure_ascii=False)
            alias_id = uid("index-alias", alias_key)
            memory["index_nodes"].append({"id": alias_id, "label": alias,
                "kind": memory["index_nodes"][-1]["kind"], "description": concept["description"],
                "scope": namespace, "source": source_name})
            hardlink_id = uid("hardlink-alias", alias_key)
            memory["hardlinks"].append({"id": hardlink_id, "abstract_id": alias_id,
                                       "target_kind": "concept", "target_id": identifier})
            citations[alias_id] = alias_evidence(concept, alias, document)
            citations[hardlink_id] = deepcopy(citations[alias_id])
    covered, stage_ids, used_concepts = [], set(), set()
    for stage_index, stage in enumerate(payload["stages"]):
        local = stage["id"]
        stage_path = f"$.stages[{stage_index}]"
        stage_context = {"stage_id": local, "stage_index": stage_index}
        if local in stage_ids:
            raise SourceBindingError("Duplicate stage ID", {"code": "duplicate_stage_id",
                "json_path": stage_path + ".id", "context": stage_context})
        stage_ids.add(local)
        first, last = stage["start_record"], stage["end_record"]
        if type(first) is not int or type(last) is not int or first not in by_index or last not in by_index or first > last:
            raise SourceBindingError("Invalid stage endpoints", {"code": "invalid_stage_endpoints",
                "json_path": stage_path, "context": stage_context, "start_record": first,
                "end_record": last, "source_records": indices})
        selected = [index for index in indices if first <= index <= last]
        covered.extend(selected)
        identifier = uid("episode", local)
        variants = []
        version_notes = stage.get("version_notes", []) if primary else stage["version_notes"]
        if primary and version_notes != []:
            raise SourceBindingError("Japanese-primary memory forbids version notes", {
                "code": "primary_version_notes_forbidden", "json_path": stage_path + ".version_notes",
                "context": stage_context, "narrative_profile": narrative_profile})
        for offset, variant in enumerate(version_notes):
            refs = evidence(variant["evidence"], allowed=set(selected),
                            path=f"{stage_path}.version_notes[{offset}].evidence",
                            context={**stage_context, "kind": "version_note", "version_index": offset})
            if set(variant["languages"]) != {r["language"] for r in variant["evidence"]}:
                raise SourceBindingError("Variant language attribution must match its citations", {
                    "code": "version_language_mismatch", "json_path": f"{stage_path}.version_notes[{offset}]",
                    "context": stage_context, "languages": variant["languages"],
                    "evidence_languages": sorted({r["language"] for r in variant["evidence"]})})
            variant_id = f"{identifier}:version:{offset + 1}"
            variants.append({**deepcopy(variant), "id": variant_id})
            citations[variant_id] = refs
        summary = stage["summary"]
        if primary and (not isinstance(summary, str) or not summary.strip()):
            raise SourceBindingError("Japanese primary summary must be nonempty text", {
                "code": "invalid_primary_summary", "json_path": stage_path + ".summary",
                "context": stage_context, "narrative_profile": narrative_profile})
        language_summaries = stage.get("language_summaries", [])
        if "language_summaries" in stage:
            if primary and (not isinstance(language_summaries, list) or len(language_summaries) != 1
                            or not isinstance(language_summaries[0], dict)
                            or set(language_summaries[0]) != {"language", "text", "evidence"}):
                raise SourceBindingError("Japanese-primary summaries require exactly one Japanese summary", {
                    "code": "invalid_primary_language_summary", "json_path": stage_path + ".language_summaries",
                    "context": stage_context, "narrative_profile": narrative_profile})
            expected_languages = ({"ja"} if primary else
                                  {lang for index in selected for lang in by_index[index]["languages"]})
            actual_languages = [item["language"] for item in language_summaries]
            if len(actual_languages) != len(set(actual_languages)) or set(actual_languages) != expected_languages:
                raise SourceBindingError("Language summaries must cover each stage language exactly once", {
                    "code": "language_coverage_mismatch", "json_path": stage_path + ".language_summaries",
                    "context": stage_context, "allowed_record_range": {"start_record": first, "end_record": last},
                    "expected_languages": sorted(expected_languages), "actual_languages": actual_languages})
            if primary and language_summaries[0]["text"] != summary:
                raise SourceBindingError("Japanese summary text must equal the stage summary exactly", {
                    "code": "primary_summary_text_mismatch", "json_path": stage_path + ".language_summaries[0].text",
                    "context": stage_context, "narrative_profile": narrative_profile})
            for offset, item in enumerate(language_summaries):
                refs = evidence(item["evidence"], allowed=set(selected),
                                path=f"{stage_path}.language_summaries[{offset}].evidence",
                                context={**stage_context, "kind": "language_summary", "language": item["language"]})
                if {ref["language"] for ref in refs} != {item["language"]}:
                    raise SourceBindingError("Language summary evidence must belong to its attributed language", {
                        "code": "summary_language_mismatch", "json_path": f"{stage_path}.language_summaries[{offset}]",
                        "context": stage_context, "language": item["language"],
                        "evidence_languages": sorted({ref["language"] for ref in refs})})
                citations[f"{identifier}:language:{offset + 1}"] = refs
            if not primary:
                summary += "\n各語言事件敘述（各自獨立，不合併為單一時間線）：\n" + "\n".join(
                    "[" + item["language"] + "] " + item["text"] for item in language_summaries)
        if variants:
            summary += "\n版本：\n" + "\n".join("[" + ",".join(v["languages"]) + "] " + v["text"] for v in variants)
        raw = [{"record": index, "languages": by_index[index]["languages"]} for index in selected]
        memory["episodes"].append({"id": identifier, "summary": summary, "source": source_name,
            "source_text": json.dumps(raw, ensure_ascii=False), "sentence_count": 0})
        citations[identifier] = [lookup_evidence(document, index, lang) for index in selected for lang in by_index[index]["languages"]]
        inventory.append({**deepcopy(stage), "id": identifier, "model_id": local, "output_kind": "episode",
                          "summary": summary, "version_notes": variants, "records": selected})
        abstract = uid("index-episode", local)
        memory["index_nodes"].append({"id": abstract, "label": stage["action"], "kind": "action",
            "description": stage["title"], "scope": namespace, "source": source_name})
        memory["hardlinks"].append({"id": uid("hardlink-episode", local), "abstract_id": abstract,
                                   "target_kind": "episode", "target_id": identifier})
        citations[abstract] = deepcopy(citations[identifier])
        citations[uid("hardlink-episode", local)] = deepcopy(citations[identifier])
        seen_links = set()
        for link_index, link in enumerate(stage["links"]):
            target = link["concept_id"]
            if target not in concepts or target in seen_links:
                raise SourceBindingError("Unknown or duplicate stage concept link", {
                    "code": "unknown_or_duplicate_concept_link", "json_path": f"{stage_path}.links[{link_index}].concept_id",
                    "context": stage_context, "concept_id": target})
            seen_links.add(target)
            used_concepts.add(target)
            link_id = uid("association", json.dumps([local, target]))
            citations[link_id] = evidence(link["evidence"], allowed=set(selected),
                                          path=f"{stage_path}.links[{link_index}].evidence",
                                          context={**stage_context, "kind": "stage_concept_link", "link_index": link_index,
                                                   "concept_id": target})
            memory["associations"].append({"id": link_id, "concept_id": uid("concept", target),
                "episode_id": identifier, "relation": "mentions", "confidence": 1.0,
                "weight": (assessed_weights[(local, target)]["weight"] if assessed_weights is not None else 1.0),
                "status": "inferred", "source": source_name})
            inventory.append({"id": link_id, "model_id": local + ":" + target, "output_kind": "association",
                "episode_id": identifier, "concept_id": uid("concept", target),
                "concept_name": concepts[target]["name"], "relation": "mentions", "evidence": deepcopy(link["evidence"]),
                **({"weight": assessed_weights[(local, target)]["weight"],
                    "weight_reason": assessed_weights[(local, target)]["reason"],
                    "weight_evidence": deepcopy(assessed_weights[(local, target)]["evidence"])}
                   if assessed_weights is not None else {})})
    if covered != indices:
        raise SourceBindingError("Stage ranges must cover every source record exactly once in order", {
            "code": "stage_coverage_or_order_mismatch", "json_path": "$.stages",
            "expected_records": indices, "actual_records": covered})
    unlinked = [uid("concept", key) for key in concepts if key not in used_concepts]
    for table, kind in (("index_nodes", "index_node"), ("exploration_edges", "exploration_edge"), ("hardlinks", "hardlink")):
        inventory.extend({**deepcopy(row), "output_kind": kind} for row in memory[table])
    product = {"memory": memory, "inventory": inventory, "citations": citations,
            "source": source, "epistemic_status": "unverified_model_inference",
            "diagnostics": {"unlinked_concept_ids": unlinked, "automatic_semantic_repair": False,
                            "binding_audit": deepcopy(payload.get("_binding_audit", [])),
                            "association_tombstones": deepcopy(payload.get("_association_tombstones", [])),
                            "alias_tombstones": deepcopy(payload.get("_alias_tombstones", []))},
            "version_binding": "version_notes have their own language-bound source citations"}
    if "_association_profile" in payload:
        product["diagnostics"]["association_profile"] = payload["_association_profile"]
    if primary:
        product.update(narrative_profile=narrative_profile,
                       version_binding=("Japanese-preferred per-record source; all original languages remain source references"
                                        if preferred else "Japanese narrative; all original languages remain source references"))
        if preferred:
            product["record_languages"] = chosen
    return product


def _validate_proposal(payload: dict, document: dict, *, narrative_profile="parallel-language-v1") -> tuple[dict | None, dict, Exception | None]:
    """Check source bindings and store shape; make no semantic judgement."""
    validation = {"passed": False, "stage": "source_binding", "errors": [],
                  "semantic_score": None, "automatic_semantic_repair": False}
    try:
        product = materialize(payload, document, narrative_profile=narrative_profile)
        # Exercise the real storage contract before any persistent import.
        with MemoryStore(":memory:") as check_store:
            check_store.import_document(product["memory"])
    except (ValueError, KeyError, TypeError) as error:
        detail = deepcopy(getattr(error, "details", {"code": "source_binding_error", "json_path": "$", "message": str(error)}))
        validation.update(error_type=type(error).__name__, reason=str(error), errors=[detail])
        return None, validation, error
    validation["passed"] = True
    return product, validation, None


def run(document: dict, output: str | Path, *, prompt_path=DEFAULT_PROMPT, schema_path=DEFAULT_SCHEMA, reasoning_effort="none",
        timeout=300, codex_path="codex", max_binding_revisions: int = 0,
        narrative_profile="parallel-language-v1") -> dict:
    """Extract, optionally request bounded model-only structural revisions.

    Each response and its validation are immutable numbered artifacts. A revision
    receives only the same source view, its previous proposal, and programmatic
    binding errors. No reference answers or semantic scores enter that request.
    """
    from .codex_cli import CodexCLIError, run_codex_json
    from .narrative_policy import (JAPANESE_PRIMARY_PROFILE, constrain_stage_schema,
                                   require_primary_source, validate_narrative_profile)
    if type(max_binding_revisions) is not int or max_binding_revisions < 0:
        raise ValueError("max_binding_revisions must be a nonnegative integer")
    validate_narrative_profile(narrative_profile)
    primary = narrative_profile == JAPANESE_PRIMARY_PROFILE
    if primary:
        require_primary_source(document)
    output = Path(output).resolve()
    source_path = Path(document["source"]["tei_path"]).resolve()
    if source_path.is_relative_to(output):
        raise ValueError("Source TEI must be outside the output directory")
    if output.exists() and any(output.iterdir()):
        raise ValueError("Output directory must be new or empty; prior evidence cannot be overwritten")
    output.mkdir(parents=True, exist_ok=True)
    from .prompt_profile import load_task_prompt, task_prompt_manifest
    prompt = load_task_prompt("core", task_path=prompt_path)
    composition = task_prompt_manifest("core", task_path=prompt_path)
    _write(output / "prompt_composition.json", composition)
    schema_bytes = Path(schema_path).read_bytes()
    schema = constrain_stage_schema(json.loads(schema_bytes), narrative_profile)
    if schema != constrain_stage_schema(json.loads(DEFAULT_SCHEMA.read_text()), narrative_profile):
        raise ValueError("Current core extraction requires the stages/concepts-only output contract")
    prompt_sha = hashlib.sha256(prompt.encode()).hexdigest()
    schema_sha = hashlib.sha256(schema_bytes).hexdigest()
    view = model_view(document)
    (output / "input.narrative.txt").write_text(view)
    (output / "system_prompt.txt").write_text(prompt)
    _write(output / "source.json", {"source": document["source"], "record_order": document["record_order"]})
    revisions = []
    audit = {"max_binding_revisions": max_binding_revisions, "proposals": revisions,
             "revision_policy": "model_only_from_programmatic_structure_feedback",
             "prompt_sha256": prompt_sha, "prompt_profile": composition["profile"],
             "prompt_composition": composition, "schema_sha256": schema_sha,
             "semantic_score": None, "automatic_semantic_repair": False}
    if primary:
        effective_path = output / "schema.effective.json"
        effective_path.write_text(json.dumps(schema, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n")
        audit.update(narrative_profile=narrative_profile, effective_schema_path=str(effective_path),
                     effective_schema_sha256=hashlib.sha256(effective_path.read_bytes()).hexdigest())
    data = {"TASK": "core", "SOURCE_TEXT": view}
    for revision in range(max_binding_revisions + 1):
        directory = output / "proposals" / f"{revision:03d}"
        directory.mkdir(parents=True)
        _write(directory / "request.json", data)
        model_directory = output / ("model" if revision == 0 else f"model-revision-{revision:03d}")
        try:
            reply = run_codex_json(workdir=model_directory, system_prompt=prompt, data=data, schema=schema,
                                   codex_path=codex_path, reasoning_effort=reasoning_effort, timeout=timeout)
        except CodexCLIError as error:
            _write(output / "structural_failure.json", {"passed": False, "stage": "model_transport",
                "error_type": type(error).__name__, "reason": error.kind,
                "raw_response_preserved": bool(revisions), "model_report": error.report["report_path"],
                "failed_revision": revision, **audit})
            raise
        payload = reply["output"]
        proposal_path = directory / "extraction.json"
        validation_path = directory / "validation.json"
        _write(proposal_path, payload)
        from .codex_cli import _validate
        try:
            _validate(payload, schema, schema)
        except (ValueError, KeyError, TypeError) as error:
            product, failure = None, error
            validation = {"passed": False, "stage": "core_output_contract", "semantic_score": None,
                          "automatic_semantic_repair": False, "reason": str(error),
                          "errors": [{"code": "invalid_core_output_contract", "message": str(error)}]}
        else:
            product, validation, failure = _validate_proposal(payload, document, narrative_profile=narrative_profile)
        _write(validation_path, validation)
        model_report = Path(reply["report_path"])
        record = {"revision": revision, "model": reply["model"], "model_workdir": str(model_directory),
                  "model_report": reply["report_path"],
                  "model_report_sha256": hashlib.sha256(model_report.read_bytes()).hexdigest() if model_report.is_file() else None,
                  "request_path": str(directory / "request.json"),
                  "request_sha256": hashlib.sha256((directory / "request.json").read_bytes()).hexdigest(),
                  "proposal_path": str(proposal_path), "proposal_sha256": hashlib.sha256(proposal_path.read_bytes()).hexdigest(),
                  "validation_path": str(validation_path), "validation_sha256": hashlib.sha256(validation_path.read_bytes()).hexdigest(),
                  "passed": validation["passed"]}
        revisions.append(record)
        audit["selected_revision"] = revision if validation["passed"] else None
        audit["last_response_revision"] = revision
        _write(output / "binding_revisions.json", audit)
        # This is the latest raw model response; immutable originals live above.
        _write(output / "extraction.json", payload)
        if validation["passed"]:
            break
        if revision == max_binding_revisions:
            _write(output / "structural_failure.json", {**validation, "raw_response_preserved": True,
                "model_report": reply["report_path"], **audit})
            raise failure
        feedback = {"passed": False, "stage": "source_binding", "errors": validation["errors"],
                    "semantic_evaluation": "not_performed"}
        data = {"TASK": "core", "SOURCE_TEXT": view, "PREVIOUS_PROPOSAL": deepcopy(payload), "STRUCTURAL_FEEDBACK": feedback}
    _write(output / "memory.json", product["memory"])
    _write(output / "inventory.json", product["inventory"])
    _write(output / "citations.json", product["citations"])
    _write(output / "diagnostics.json", product["diagnostics"])
    with MemoryStore(output / "memory.sqlite") as store:
        store.import_document(product["memory"])
        counts = store.statistics()
        exported = store.export_document()
    _write(output / "persisted_memory.json", exported)
    report = {"source": document["source"], "counts": counts, "model": reply["model"],
              "model_input_format": "natural-language-japanese-primary-v1",
              "prompt_sha256": prompt_sha,
              "prompt_path": str(Path(prompt_path).resolve()),
              "schema_path": str(Path(schema_path).resolve()),
              "schema_sha256": schema_sha,
              "reasoning_effort": reasoning_effort,
              "input_sha256": hashlib.sha256(view.encode()).hexdigest(),
              "semantic_review": "not_yet_evaluated", "model_report": reply["report_path"],
              "selected_proposal_path": str(proposal_path), "selected_proposal_sha256": record["proposal_sha256"],
              "binding_revisions": audit}
    if primary:
        report.update(narrative_profile=narrative_profile, effective_schema_path=str(effective_path),
                      effective_schema_sha256=audit["effective_schema_sha256"])
    _write(output / "extraction_report.json", report)
    return report
