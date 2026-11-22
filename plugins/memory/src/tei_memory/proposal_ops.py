"""Apply constrained model deltas and bind proposals to source locators.

Evidence locators establish which original text is cited, not whether an
abstract concept is entailed or its occurrence list is semantically complete.
Only the program supplies or derives episode associations. Internal ``_`` fields preserve
audit records and deletion tombstones; they are never model-editable fields.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib

from .source import lookup_evidence



class SourceBindingError(ValueError):
    """A source-reference failure with machine-readable, nonsemantic context."""

    def __init__(self, message: str, details: dict):
        self.details = {"message": message, **deepcopy(details)}
        super().__init__(message + " at " + details.get("json_path", "$"))


def _fail(message, code, path="$", **details):
    raise SourceBindingError(message, {"code": code, "json_path": path, **details})


def _fields(value, required, path):
    if not isinstance(value, dict) or set(value) != set(required):
        _fail("Delta fields must match the permitted operation exactly", "invalid_delta_fields", path,
              expected_fields=sorted(required))


def _identifier(value, path):
    if not isinstance(value, str) or not value:
        _fail("IDs must be nonempty strings", "invalid_id", path)
    return value


def _reason(value, path):
    if not isinstance(value, str) or not value.strip():
        _fail("Deletion and merge decisions require a reason", "missing_delta_reason", path)


def _list(value, path):
    if not isinstance(value, list):
        _fail("Expected an array", "invalid_delta_array", path)
    return value


def _concept_map(payload):
    found = {}
    for offset, concept in enumerate(payload["concepts"]):
        local = _identifier(concept["id"], f"$.concepts[{offset}].id")
        if local in found:
            _fail("Duplicate concept ID", "duplicate_concept_id", f"$.concepts[{offset}].id", concept_id=local)
        found[local] = concept
    return found


def _union(first, second, key):
    result, seen = [], set()
    for row in [*first, *second]:
        marker = key(row)
        if marker not in seen:
            seen.add(marker)
            result.append(deepcopy(row))
    return result


def _evidence(rows, document, path):
    if not isinstance(rows, list) or not rows:
        _fail("Every derived entry/link/variant requires evidence", "empty_evidence", path)
    by_index = {record["index"]: record for record in document["records"]}
    seen = set()
    for offset, row in enumerate(rows):
        at = f"{path}[{offset}]"
        if not isinstance(row, dict) or set(row) != {"record", "language"}:
            _fail("Evidence must contain only record and language", "invalid_evidence_fields", at)
        index, language = row["record"], row["language"]
        if type(index) is not int or index not in by_index:
            _fail("Evidence record is missing or outside its stage", "unknown_evidence_record", at,
                  record=index, language=language)
        if not isinstance(language, str) or language not in by_index[index]["languages"]:
            _fail("Unknown record/language evidence", "unknown_evidence_language", at,
                  record=index, language=language)
        marker = index, language
        if marker in seen:
            _fail("Duplicate evidence record/language", "duplicate_evidence", at,
                  record=index, language=language)
        seen.add(marker)
        reference = lookup_evidence(document, index, language)
        text = by_index[index]["languages"][language]
        speaker = by_index[index].get("speakers", {}).get(language, "")
        if (reference.get("record_index") != index or reference.get("language") != language
                or reference.get("text") != text
                or reference.get("text_sha256") != hashlib.sha256(text.encode()).hexdigest()
                or reference.get("speaker_text", "") != speaker
                or reference.get("speaker_text_sha256") != hashlib.sha256(speaker.encode()).hexdigest()
                or reference.get("tei_sha256") != document["source"]["tei_sha256"]):
            _fail("Evidence does not match its exact original source binding", "inconsistent_source_binding", at,
                  record=index, language=language)
    return deepcopy(rows)


def alias_match(concept, alias, document):
    """Find literal or ordered-character candidates within one cited field."""
    if not alias:
        return []
    found = []
    for row in concept['evidence']:
        reference = lookup_evidence(document, row['record'], row['language'])
        for field in ('text', 'speaker_text'):
            text = reference.get(field, '')
            start = text.find(alias)
            if start >= 0:
                found.append({'mode': 'literal', 'field': field, 'start': start,
                              'end': start + len(alias), 'reference': reference})
                continue
            positions, cursor = [], 0
            for character in alias:
                position = text.find(character, cursor)
                if position < 0:
                    break
                positions.append(position)
                cursor = position + 1
            if len(positions) == len(alias):
                found.append({'mode': 'wildcard', 'field': field, 'start': positions[0],
                              'end': cursor, 'reference': reference})
    return found


def alias_review_key(concept, alias):
    return {'concept_id': concept['id'], 'alias': alias, 'evidence': deepcopy(concept['evidence'])}


def alias_evidence(concept: dict, alias: str, document: dict) -> list[dict]:
    """Nonliteral aliases require a source-bound, program-owned review proof."""
    matches = alias_match(concept, alias, document)
    literal = [match['reference'] for match in matches if match['mode'] == 'literal']
    if literal:
        return literal
    if alias_review_key(concept, alias) in document.get('_reviewed_aliases', []):
        return [match['reference'] for match in matches if match['mode'] == 'wildcard']
    # Benchmark semantic adjudication is opt-in. The producer reconstructs this
    # private field only after verifying its immutable model decision. No model
    # schema accepts it, and an approval cannot move to another concept/source.
    for approval in document.get('_reviewed_semantic_aliases', []):
        proof = approval.get('proof_sha256', '')
        if (approval.get('concept') == concept and approval.get('alias') == alias
                and approval.get('source_sha256') == document['source']['tei_sha256']
                and isinstance(proof, str) and len(proof) == 64
                and all(c in '0123456789abcdef' for c in proof)):
            references = [lookup_evidence(document, row['record'], row['language'])
                          for row in concept['evidence']]
            if references and approval.get('references') == references:
                return references
    return []


def _explicit_associations(payload):
    if "_association_profile" not in payload:
        return False
    if payload["_association_profile"] != "explicit-source-v1":
        _fail("Unknown association profile", "unknown_association_profile", "$._association_profile")
    return True


def derive_links(payload: dict) -> dict:
    """Copy explicit links, or derive unmarked links from evidence × ranges.

    Explicit links require source validation through normalize_proposal before
    use; this source-free helper never adds or repairs explicit associations.
    """
    explicit = _explicit_associations(payload)
    result = deepcopy(payload)
    if explicit:
        return result
    blocked = {(row["stage_id"], row["concept_id"])
               for row in result.get("_association_tombstones", [])}
    for stage in result["stages"]:
        stage["links"] = []
        for concept in result["concepts"]:
            if (stage["id"], concept["id"]) in blocked:
                continue
            rows = [deepcopy(row) for row in concept["evidence"]
                    if stage["start_record"] <= row["record"] <= stage["end_record"]]
            if rows:
                stage["links"].append({"concept_id": concept["id"], "evidence": rows})
    return result


def normalize_proposal(payload: dict, document: dict) -> dict:
    """Validate source locators, prune unbound aliases, and bind associations.

    Program-owned explicit-source-v1 links are validated and preserved.
    Otherwise existing model-supplied links are ignored. Duplicate core evidence is an
    error; delta unions explicitly deduplicate evidence before normalization.
    The input objects and source snapshot are never changed.
    """
    from .natural_source import verify_source_snapshot
    explicit = _explicit_associations(payload)
    result = deepcopy(payload)
    indices = [record["index"] for record in document["records"]]
    if len(indices) != len(set(indices)):
        raise ValueError("Source contains duplicate record indices")
    verify_source_snapshot(document)
    concepts = _concept_map(result)
    audit = result.setdefault("_binding_audit", [])
    deleted_aliases = {(row["concept_id"], row["alias"])
                       for row in result.get("_alias_tombstones", [])}
    for offset, concept in enumerate(result["concepts"]):
        path = f"$.concepts[{offset}]"
        concept["evidence"] = _evidence(concept["evidence"], document, path + ".evidence")
        aliases = _list(concept["aliases"], path + ".aliases")
        retained = []
        for alias_offset, alias in enumerate(aliases):
            if not isinstance(alias, str) or not alias:
                _fail("Aliases must be nonempty strings", "invalid_alias", f"{path}.aliases[{alias_offset}]")
            if alias in retained:
                continue
            if (concept["id"], alias) in deleted_aliases:
                continue
            if alias_evidence(concept, alias, document):
                retained.append(alias)
            else:
                audit.append({"operation": "alias_rejected", "concept_id": concept["id"], "alias": alias,
                              "reason": "alias_not_in_cited_source", "evidence": deepcopy(concept["evidence"])})
        concept["aliases"] = retained
    # Endpoint semantics and total coverage are also checked by materialize.
    # Validate types here so an invalid range cannot influence association math.
    for offset, stage in enumerate(result["stages"]):
        first, last = stage["start_record"], stage["end_record"]
        if (type(first) is not int or type(last) is not int or first not in indices
                or last not in indices or first > last):
            _fail("Invalid stage endpoints", "invalid_stage_endpoints", f"$.stages[{offset}]",
                  start_record=first, end_record=last, source_records=indices)
        if explicit:
            path = f"$.stages[{offset}].links"
            links = _list(stage.get("links"), path)
            seen = set()
            for link_offset, link in enumerate(links):
                at = f"{path}[{link_offset}]"
                if not isinstance(link, dict) or set(link) != {"concept_id", "evidence"}:
                    _fail("Links must contain only concept_id and evidence", "invalid_link_fields", at)
                local = _identifier(link["concept_id"], at + ".concept_id")
                if local not in concepts or local in seen:
                    _fail("Unknown or duplicate stage concept link", "unknown_or_duplicate_concept_link",
                          at + ".concept_id", concept_id=local)
                seen.add(local)
                link["evidence"] = _evidence(link["evidence"], document, at + ".evidence")
                for evidence_offset, row in enumerate(link["evidence"]):
                    if not first <= row["record"] <= last:
                        _fail("Evidence record is outside its stage", "evidence_outside_stage",
                              f"{at}.evidence[{evidence_offset}]", record=row["record"],
                              language=row["language"], start_record=first, end_record=last)
    return derive_links(result)


def _resolve(result, local):
    redirects = result.get("_concept_redirects", {})
    seen = set()
    while local in redirects:
        if local in seen:
            _fail("Concept redirect cycle", "concept_redirect_cycle")
        seen.add(local)
        local = redirects[local]
    return local


def apply_identity_delta(payload: dict, decisions: list[dict], document: dict) -> dict:
    """Merge only specified IDs, retaining the keep concept's text fields."""
    result = normalize_proposal(payload, document)
    _list(decisions, "$")
    for offset, decision in enumerate(decisions):
        path = f"$[{offset}]"
        _fields(decision, {"keep", "merge", "reason"}, path)
        _reason(decision["reason"], path + ".reason")
        keep = _resolve(result, _identifier(decision["keep"], path + ".keep"))
        merges = _list(decision["merge"], path + ".merge")
        concepts = _concept_map(result)
        if keep not in concepts:
            _fail("Unknown keep concept ID", "unknown_concept_id", path + ".keep", concept_id=keep)
        merge_ids = []
        for merge_offset, value in enumerate(merges):
            local = _resolve(result, _identifier(value, f"{path}.merge[{merge_offset}]"))
            if local == keep:
                _fail("A concept cannot be merged into itself", "self_merge", path, concept_id=keep)
            if local not in concepts:
                _fail("Unknown merge concept ID", "unknown_concept_id", path, concept_id=local)
            if local not in merge_ids:
                merge_ids.append(local)
        target = concepts[keep]
        for local in merge_ids:
            other = concepts[local]
            target["evidence"] = _union(target["evidence"], other["evidence"], lambda row: (row["record"], row["language"]))
            target["aliases"] = _union(target["aliases"], other["aliases"], lambda alias: alias)
            result.setdefault("_concept_redirects", {})[local] = keep
        result["concepts"] = [row for row in result["concepts"] if row["id"] not in merge_ids]
        for tombstone in result.get("_association_tombstones", []):
            tombstone["concept_id"] = _resolve(result, tombstone["concept_id"])
        for tombstone in result.get("_alias_tombstones", []):
            tombstone["concept_id"] = _resolve(result, tombstone["concept_id"])
        result["_binding_audit"].append({"operation": "identity_merge", "keep": keep,
                                         "merge": merge_ids, "reason": decision["reason"]})
    return normalize_proposal(result, document)


def apply_graph_delta(payload: dict, delta: dict, document: dict) -> dict:
    """Add new IDs/evidence only; repeated IDs retain existing concept text."""
    _fields(delta, {"new_concepts", "evidence_additions"}, "$")
    result = normalize_proposal(payload, document)
    for offset, proposed in enumerate(_list(delta["new_concepts"], "$.new_concepts")):
        path = f"$.new_concepts[{offset}]"
        _fields(proposed, {"id", "name", "kind", "description", "aliases", "evidence"}, path)
        local = _resolve(result, _identifier(proposed["id"], path + ".id"))
        incoming = deepcopy(proposed)
        incoming["id"] = local
        incoming["evidence"] = _evidence(incoming["evidence"], document, path + ".evidence")
        _list(incoming["aliases"], path + ".aliases")
        existing = _concept_map(result).get(local)
        if existing is None:
            result["concepts"].append(incoming)
        else:
            existing["evidence"] = _union(existing["evidence"], incoming["evidence"], lambda row: (row["record"], row["language"]))
            result["_binding_audit"].append({"operation": "graph_existing_id_deduplicated", "concept_id": local})
    for offset, addition in enumerate(_list(delta["evidence_additions"], "$.evidence_additions")):
        path = f"$.evidence_additions[{offset}]"
        _fields(addition, {"concept_id", "evidence"}, path)
        local = _resolve(result, _identifier(addition["concept_id"], path + ".concept_id"))
        concepts = _concept_map(result)
        if local not in concepts:
            _fail("Unknown evidence target concept", "unknown_concept_id", path, concept_id=local)
        rows = _evidence(addition["evidence"], document, path + ".evidence")
        concepts[local]["evidence"] = _union(concepts[local]["evidence"], rows, lambda row: (row["record"], row["language"]))
    return normalize_proposal(result, document)


def apply_claim_review_delta(payload: dict, delta: dict, document: dict) -> dict:
    """Apply deletions only, remembering association removals across derivation."""
    _fields(delta, {"delete_concepts", "delete_associations", "delete_aliases"}, "$")
    result = normalize_proposal(payload, document)
    concepts = _concept_map(result)
    stage_ids = {stage["id"] for stage in result["stages"]}
    for key, required in (("delete_concepts", {"concept_id", "reason"}),
                          ("delete_associations", {"stage_id", "concept_id", "reason"}),
                          ("delete_aliases", {"concept_id", "alias", "reason"})):
        _list(delta[key], "$." + key)
        for offset, deletion in enumerate(delta[key]):
            path = f"$.{key}[{offset}]"
            _fields(deletion, required, path)
            _reason(deletion["reason"], path + ".reason")
            local = _resolve(result, _identifier(deletion["concept_id"], path + ".concept_id"))
            if local not in concepts:
                _fail("Unknown deletion target concept", "unknown_concept_id", path, concept_id=local)
            if key == "delete_associations":
                stage = deletion["stage_id"]
                if stage not in stage_ids:
                    _fail("Unknown deletion target stage", "unknown_stage_id", path, stage_id=stage)
                if not any(row["concept_id"] == local for item in result["stages"] if item["id"] == stage for row in item["links"]):
                    _fail("Unknown deletion target association", "unknown_association", path,
                          stage_id=stage, concept_id=local)
                tombstone = {**deepcopy(deletion), "concept_id": local}
                result.setdefault("_association_tombstones", []).append(tombstone)
            elif key == "delete_aliases":
                if deletion["alias"] not in concepts[local]["aliases"]:
                    _fail("Unknown deletion target alias", "unknown_alias", path, concept_id=local)
                concepts[local]["aliases"].remove(deletion["alias"])
                result.setdefault("_alias_tombstones", []).append({**deepcopy(deletion), "concept_id": local})
            else:
                result["concepts"] = [row for row in result["concepts"] if row["id"] != local]
            result["_binding_audit"].append({"operation": key, **deepcopy(deletion), "concept_id": local})
    return normalize_proposal(result, document)
