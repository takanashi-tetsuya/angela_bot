"""Build an auditable L1 navigation index from completed, unchanged L2 records.

Matching is deliberately mechanical: NFC text, collapsed whitespace, and
case-sensitive equality. Source classifications are required for actions and
entities; names alone do not establish either. Pattern frequency counts distinct
Concept IDs divided by all L2 Concept IDs as a diagnostic, never an eligibility
threshold. Every source group, including a singleton, can receive review.
"""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing, nullcontext
from copy import deepcopy
from dataclasses import asdict, dataclass, field
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Iterable
import unicodedata

from .store import MemoryStore, _RECORDS
from .types import ExplorationEdge, HardLink, IndexNode


_SOURCE_KINDS = frozenset({"action", "person", "organization", "object", "place", "topic", "other",
                           "relation", "meta_relation"})
_ENTITY_KINDS = frozenset({"person", "organization", "object", "place"})
_MECHANICAL_KINDS = _ENTITY_KINDS | {"action"}
_PATTERN_SELECTION_CONTRACT = "all-nonmechanical-source-groups-v2"


def normalized_label(value: str) -> str:
    """Exact normalized text only; no case folding, stemming, or alias guesses."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Index labels must be nonempty text")
    return " ".join(unicodedata.normalize("NFC", value).split())


def _identity(*parts) -> str:
    data = json.dumps(["sennmem-index-build-v1", *parts], ensure_ascii=False,
                      separators=(",", ":")).encode("utf-8")
    return "l1:" + hashlib.sha256(data).hexdigest()


def _l2_digest(store):
    digest = hashlib.sha256()
    for table in ("concepts", "episodes", "associations"):
        digest.update(table.encode("ascii"))
        for row in store._db.execute(f'SELECT * FROM {table} ORDER BY id'):
            digest.update(json.dumps(asdict(_RECORDS[table](**dict(row))), ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode("utf-8"))
            digest.update(b"\n")
    return digest.hexdigest()


def _pattern_payload(candidates):
    return {
        "task": "review_reusable_explanation", "purpose": "main_review", "candidates": candidates,
        "candidate_selection_contract": _PATTERN_SELECTION_CONTRACT,
        "instruction": "Independently review each supplied context batch of a source Concept group as a reusable "
                       "explanation pattern that may describe a person or thing. Names and frequency are not proof. "
                       "Frequency is diagnostic only; a single occurrence is eligible for approval. "
                       "The frequency count and denominator describe the complete group, not this context batch. "
                       "Every original Concept is reviewed in exactly one context batch without sampling or truncation. "
                       "Approve the whole group only if every context batch approves. Return one decision per supplied "
                       "candidate, with its candidate_id, reusable boolean, and nonempty reason. "
                       "Do not create source facts, names, relations, or targets.",
        "output_contract": {"decisions": [{"candidate_id": "supplied candidate ID", "reusable": True,
                                              "reason": "source-grounded explanation"}]}}


def _payload_size(candidates):
    return len(json.dumps(_pattern_payload(candidates), ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False))


def _pattern_batches(candidates, reviewer):
    """Preflight every full record before any call, then pack bounded contexts."""
    configured_limit = getattr(reviewer, "request_max_chars", None)
    if configured_limit is not None and (type(configured_limit) is not int or configured_limit <= 0):
        raise ValueError("Pattern reviewer request_max_chars must be a positive integer")
    # ConfiguredModel additionally wraps DATA in its own system instructions.
    # Reserve ample space for that wrapper instead of testing the wire limit.
    budget = min(100_000, configured_limit - 8_000) if configured_limit is not None else 100_000
    if budget <= 0:
        raise ValueError("Pattern reviewer request bound leaves no room for source Concepts")
    contexts = []
    for candidate in candidates:
        maximum_parts = len(candidate["concepts"])

        def context(records, index, count):
            return {**{key: value for key, value in candidate.items() if key not in {"concepts", "concept_ids"}},
                    "concept_ids": [row["id"] for row in records], "concepts": list(records),
                    "context_batch": {"index": index, "count": count, "concept_count": len(records)}}

        parts, records = [], []
        for record in candidate["concepts"]:
            if _payload_size([context([*records, record], maximum_parts, maximum_parts)]) > budget:
                if records:
                    parts.append(records)
                records = [record]
                if _payload_size([context(records, maximum_parts, maximum_parts)]) > budget:
                    raise ValueError("A single Concept exceeds the bounded pattern review request; nothing was truncated")
            else:
                records.append(record)
        if records:
            parts.append(records)
        contexts.extend(context(records, index, len(parts)) for index, records in enumerate(parts, 1))
    batches, batch = [], []
    for context in contexts:
        if (any(row["id"] == context["id"] for row in batch)
                or _payload_size([*batch, context]) > budget):
            batches.append(batch)
            batch = []
        batch.append(context)
    if batch:
        batches.append(batch)
    return batches, budget


def _pattern_decisions(value, expected):
    if not isinstance(value, dict) or set(value) != {"decisions"} or not isinstance(value["decisions"], list):
        raise ValueError("Pattern review must return only decisions")
    seen, result = set(), []
    for decision in value["decisions"]:
        if (not isinstance(decision, dict) or set(decision) != {"candidate_id", "reusable", "reason"}
                or type(decision["reusable"]) is not bool
                or not isinstance(decision["reason"], str) or not decision["reason"].strip()):
            raise ValueError("Invalid reusable pattern review decision")
        identifier = decision["candidate_id"]
        if not isinstance(identifier, str) or identifier not in expected or identifier in seen:
            raise ValueError("Pattern review decisions must name each candidate exactly once")
        seen.add(identifier)
        result.append(dict(decision))
    if seen != set(expected):
        raise ValueError("Pattern review omitted a candidate")
    return result


@dataclass(frozen=True)
class ConceptClassification:
    """An existing source annotation, not a classifier's inferred new L2 fact."""
    concept_id: str
    kind: str
    source: str
    label: str = ""
    group_id: str = ""
    aliases: tuple[str, ...] = ()

    def __post_init__(self):
        for key in ("concept_id", "source"):
            value = getattr(self, key)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"Classification {key} must be nonempty text")
        if self.kind not in _SOURCE_KINDS:
            raise ValueError("Unsupported source concept kind")
        for key in ("label", "group_id"):
            if not isinstance(getattr(self, key), str):
                raise ValueError(f"Classification {key} must be text")
        if (not isinstance(self.aliases, tuple)
                or any(not isinstance(value, str) or not value.strip() for value in self.aliases)):
            raise ValueError("Classification aliases must be a tuple of source terms")


@dataclass(frozen=True)
class RelationSpec:
    """A sourced, structured L1 relation with existing Concept hardlink targets.

    The node must be made with IndexNode.structured. Participants reference L1
    node IDs, including other relation nodes for a meta_relation. No relationship
    is derived by parsing a Concept's free-text description.
    """
    node: IndexNode
    concept_ids: tuple[str, ...]

    def __post_init__(self):
        if not isinstance(self.node, IndexNode) or self.node.kind not in {"relation", "meta_relation"}:
            raise ValueError("RelationSpec requires a structured relation or meta_relation IndexNode")
        if not getattr(self.node, "structure", None):
            raise ValueError("RelationSpec requires explicit participant structure")
        if (not isinstance(self.concept_ids, tuple) or not self.concept_ids
                or any(not isinstance(value, str) or not value.strip() for value in self.concept_ids)
                or len(set(self.concept_ids)) != len(self.concept_ids)):
            raise ValueError("RelationSpec requires unique existing Concept IDs")


@dataclass(frozen=True)
class IndexBuildPlan:
    """Additions to L1 only. Existing index records and every L2 record are kept."""
    index_nodes: tuple[IndexNode, ...]
    exploration_edges: tuple[ExplorationEdge, ...]
    hardlinks: tuple[HardLink, ...]
    audit: dict
    _constraint_guard: object = field(default=None, compare=False, repr=False)

    def to_dict(self):
        return {"format": "sennmem-l1-index-build-v2",
                "index_nodes": [asdict(row) for row in self.index_nodes],
                "exploration_edges": [asdict(row) for row in self.exploration_edges],
                "hardlinks": [asdict(row) for row in self.hardlinks],
                "audit": json.loads(json.dumps(self.audit, ensure_ascii=False))}

    def apply(self, store: MemoryStore):
        """Atomically add the plan to an explicitly writable, unpublished store."""
        # Insert only L1 tables; never even upsert an unchanged L2 row. Defer
        # structured references until every new abstract node is present.
        if self.audit.get('identity_constraints') is not None and self._constraint_guard is None:
            raise ValueError('Restored identity-constrained plans require a fresh verified constraint guard')
        with (self._constraint_guard() if self._constraint_guard else nullcontext()), store._transaction():
            if _l2_digest(store) != self.audit["source_l2_sha256"]:
                raise ValueError("L2 changed after the index plan was built")
            original = {key: {row.id: asdict(row) for row in getattr(store, key)()}
                        for key in ("index_nodes", "exploration_edges", "hardlinks")}
            for key in ("index_nodes", "exploration_edges", "hardlinks"):
                for record in getattr(self, key):
                    row = asdict(record)
                    if row["id"] in original[key] and original[key][row["id"]] != row:
                        raise ValueError("L1 build identity conflicts with an existing record")
            for key in ("index_nodes", "exploration_edges", "hardlinks"):
                for record in getattr(self, key):
                    store._put(key, record, validate_structure=False)
            store._validate_index_structure()


def _catalog_rows(db, query):
    cursor = db.execute(query)
    columns = [column[0] for column in cursor.description]
    return (dict(zip(columns, row)) for row in cursor)


def classifications_from_catalog(store: MemoryStore, catalog: str | Path | sqlite3.Connection) -> tuple[ConceptClassification, ...]:
    """Read original proposal kind annotations and existing person membership.

    Release catalog inventory preserves the proposal kinds that the native
    Concept record intentionally does not contain. All IDs and names are checked
    against the supplied diffusion store; no live receipt or source is edited.
    """
    concepts = {row.id: row for row in store.concepts()}
    result = []
    context = (nullcontext(catalog) if isinstance(catalog, sqlite3.Connection)
               else closing(sqlite3.connect(Path(catalog).expanduser().resolve(strict=True).as_uri() + "?mode=ro", uri=True)))
    with context as db:
        if ([tuple(row) for row in db.execute("PRAGMA integrity_check")] != [("ok",)]
                or db.execute("PRAGMA foreign_key_check").fetchall()):
            raise ValueError("Invalid source catalog integrity")
        mappings = {(row["block"], row["native_id"]): row["id"]
                    for row in _catalog_rows(db, "SELECT id, block, native_id FROM concepts")}
        people = {row["concept_id"]: (str(row["entity_id"]), row["name"])
                  for row in _catalog_rows(db, "SELECT m.concept_id,m.entity_id,e.name FROM entity_members m "
                                               "JOIN entities e ON e.id=m.entity_id")}
        person_terms = defaultdict(set)
        seen = set()
        for block in _catalog_rows(db, "SELECT block,metadata_json FROM blocks ORDER BY block"):
            metadata = json.loads(block["metadata_json"])
            for row in metadata["inventory"]:
                if row.get("output_kind") != "concept":
                    continue
                key = block["block"], row["id"]
                if key not in mappings:
                    raise ValueError("Catalog inventory has no native Concept mapping")
                identifier = mappings[key]
                if identifier in seen or identifier not in concepts:
                    raise ValueError("Catalog Concept mapping is duplicate or absent from L2")
                seen.add(identifier)
                if row.get("name") != concepts[identifier].name:
                    raise ValueError("Catalog Concept name differs from L2")
                kind = row.get("kind")
                if kind not in _SOURCE_KINDS:
                    raise ValueError("Catalog inventory has an unsupported Concept kind")
                label, group_id = "", ""
                if identifier in people:
                    if kind != "person":
                        raise ValueError("Catalog person membership conflicts with source kind")
                    person, label = people[identifier]
                    group_id = "catalog-person:" + person
                    terms = [row["name"], *row.get("aliases", [])]
                    if any(not isinstance(term, str) or not term.strip() for term in terms):
                        raise ValueError("Catalog person names and aliases must be nonempty text")
                    person_terms[person].update(terms)
                elif kind == "person":
                    raise ValueError("Catalog source person has no entity membership")
                aliases = row.get("aliases", [])
                if (not isinstance(aliases, list)
                        or any(not isinstance(value, str) or not value.strip() for value in aliases)):
                    raise ValueError("Catalog aliases must be original nonempty source terms")
                result.append(ConceptClassification(identifier, kind, "catalog:proposal-inventory", label, group_id,
                                                    tuple([row["name"], *aliases])))
        if seen != set(mappings.values()) or seen != set(concepts):
            raise ValueError("Incomplete catalog Concept inventory")
        if set(people) - seen or any(label not in person_terms[person] for person, label in people.values()):
            raise ValueError("Catalog entity name is not supported by source person names or aliases")
    return tuple(result)


def _existing_classifications(store, classified):
    nodes = {row.id: row for row in store.index_nodes()}
    inferred = {}
    for link in store.hardlinks():
        if link.target_kind != "concept" or link.target_id in classified:
            continue
        node = nodes[link.abstract_id]
        # Legacy 'thing' also contains topic concepts. It is not proof of entity.
        if node.kind not in {"action", "person"}:
            continue
        previous = inferred.get(link.target_id)
        if previous is not None and previous.kind != node.kind:
            raise ValueError("Existing source L1 kinds conflict for one Concept")
        inferred[link.target_id] = ConceptClassification(link.target_id, node.kind, "existing-l1-declaration")
    return tuple(inferred.values())


def _constrained_person_groups(groups, classified, concepts, rules):
    """Partition existing catalog groups without guessing unknown identities.

    Known reviewed Concept memberships define partitions. A member whose name
    could join two separated groups stays a singleton pending entry. Every
    proposed union is checked as a whole, so a later shared alias cannot bridge
    two reviewed groups back together.
    """
    result, pending, partitions = {}, set(rules.pending), []
    terms = {identifier: {normalized_label(value) for value in
             (concepts[identifier].name, *classified[identifier].aliases)}
             for identifier in classified if classified[identifier].kind == 'person'}
    for identifier in set(rules.profiles) | rules.pending:
        if identifier not in terms:
            raise ValueError('Inherited person membership has no current person source classification')
    decision_terms = [[set().union(*(terms[identifier] for identifier in members)) if members else set()
                       for members in row['groups']] for row in rules.decisions]
    for (kind, group), members in sorted(groups.items()):
        if kind != 'person':
            result[kind, group] = members
            continue
        identifiers = {identifier for identifier, _ in members}
        ambiguous = {identifier for identifier in identifiers if identifier not in rules.profiles
                     and any(sum(bool(terms[identifier] & known) for known in choices) >= 2
                             for choices in decision_terms)}
        affected = bool(identifiers.intersection(set(rules.profiles) | rules.pending) or ambiguous)
        if not affected:
            result[kind, group] = members
            continue
        buckets = defaultdict(list)
        for identifier, _ in members:
            profile = rules.profiles.get(identifier)
            if identifier in rules.pending or not profile:
                pending.add(identifier)
                key = ('pending', identifier)
            else:
                key = ('reviewed', profile)
            buckets[key].append((identifier, normalized_label(concepts[identifier].name)))
        published_groups = []
        for key, selected in sorted(buckets.items()):
            if rules.is_forbidden_union(identifier for identifier, _ in selected):
                raise ValueError('Reviewed person partition contains a forbidden member union')
            partition_id = _identity('reviewed-person-partition', group, key)
            result[kind, partition_id] = selected
            published_groups.append({'group': partition_id, 'concept_ids': [identifier for identifier, _ in selected],
                                     'membership_status': key[0]})
        partitions.append({'original_group': group, 'partitions': published_groups})
    return result, {'base_versions': list(rules.base_versions), 'decision_ids': [row['id'] for row in rules.decisions],
                    'constraint_revision': rules.revision,
                    'member_signature_contract': 'sennmem-person-l2-source-v1',
                    'inheritance': 'explicit_lineage_and_exact_member_source_verification',
                    'person_partitions': partitions, 'pending_concept_ids': sorted(pending)}


def build_index_plan(store: MemoryStore, *, catalog: str | Path | sqlite3.Connection | None = None,
                     classifications: Iterable[ConceptClassification] = (),
                     relations: Iterable[RelationSpec] = (), main_review=None,
                     main_extraction=None, automatic_relations=False, automatic=False,
                     action_workers=1, identity_constraints=None,
                     constraint_base_versions=None, packet_profile='source_grounded') -> IndexBuildPlan:
    """Create exact action/entity groups and review every remaining source group.

    ``main_review`` is an explicit backend exposing ``request(payload)``. Its
    only authority here is a reusable-pattern boolean for each fixed candidate;
    it cannot invent names, participants, hardlink targets, or concrete facts.
    Omitted review leaves candidates pending, rather than approving them.
    """
    if type(automatic) is not bool or type(automatic_relations) is not bool:
        raise ValueError("Automatic index options must be booleans")
    if type(action_workers) is not int or not 1 <= action_workers <= 128:
        raise ValueError('action_workers must be an integer from 1 to 128')
    if packet_profile not in {'source_grounded', 'published_l2_facts'}:
        raise ValueError('Unknown L1 packet_profile')
    if automatic and catalog is None:
        raise ValueError("Automatic source action abstraction requires the original source catalog")
    source_l2_digest = _l2_digest(store)
    if identity_constraints is None and constraint_base_versions is not None:
        raise ValueError('Constraint lineage requires an explicit identity_constraints store')
    identity_rules = None
    if identity_constraints is not None:
        if constraint_base_versions is None:
            bound = getattr(identity_constraints, 'base_version', None)
            if bound is None:
                raise ValueError('Identity rebuild requires explicit constraint_base_versions lineage')
            constraint_base_versions = [bound]
        identity_rules = identity_constraints.validate_member_universe(store, base_versions=constraint_base_versions)
    concepts = {row.id: row for row in store.concepts()}
    total = len(concepts)
    annotations = list(classifications_from_catalog(store, catalog) if catalog is not None else ())
    annotations.extend(classifications)
    classified = {}
    for row in annotations:
        if not isinstance(row, ConceptClassification):
            raise ValueError("classifications require ConceptClassification records")
        row.__post_init__()
        if row.concept_id not in concepts:
            raise ValueError("Classification refers to a missing L2 Concept")
        if row.concept_id in classified:
            raise ValueError("A Concept must have exactly one source classification")
        classified[row.concept_id] = row
    if not automatic:
        for row in _existing_classifications(store, classified):
            classified[row.concept_id] = row

    groups = defaultdict(list)
    for identifier, annotation in sorted(classified.items()):
        if annotation.kind in (_ENTITY_KINDS if automatic else _MECHANICAL_KINDS):
            label = normalized_label(annotation.label or concepts[identifier].name)
            group = annotation.group_id or label
            groups[(annotation.kind, group)].append((identifier, label))
    identity_audit = None
    if identity_rules is not None:
        groups, identity_audit = _constrained_person_groups(groups, classified, concepts, identity_rules)
    nodes, edges, links = [], [], []
    original_nodes = {row.id: row for row in store.index_nodes()}
    concept_nodes = defaultdict(set)
    for link in store.hardlinks():
        if link.target_kind == "concept":
            concept_nodes[link.target_id].add(link.abstract_id)
    if identity_rules is not None:
        original_members = defaultdict(set)
        for target, owners in concept_nodes.items():
            for owner in owners:
                if original_nodes[owner].kind == 'person':
                    original_members[owner].add(target)
        if any(identity_rules.is_forbidden_union(members) for members in original_members.values()):
            raise ValueError('Existing L1 contains a reviewed forbidden person union; apply the approved '
                             'navigation version before rebuilding rather than preserving that old node')
        pending_members = set(identity_audit['pending_concept_ids'])
        if any(members & pending_members and len(members) > 1 for members in original_members.values()):
            raise ValueError('Existing L1 has a pending person member mixed into an assigned group; '
                             'explicit reviewed hardlink removal/reallocation is required before rebuilding')
    for (source_kind, group), members in sorted(groups.items()):
        label = members[0][1]
        kind = "action" if source_kind == "action" else "person" if source_kind == "person" else "thing"
        identifier = _identity("mechanical", source_kind, group)
        nodes.append(IndexNode(identifier, label, kind, source="l1-build:exact-source-kind-v1"))
        links.extend(HardLink(_identity("hardlink", identifier, target), identifier, "concept", target)
                     for target, _ in members)
        if automatic:
            # These terms were independently source-reviewed during L2
            # publication. Alias navigation never changes a concrete identity.
            terms = defaultdict(set)
            for target, _ in members:
                for term in (concepts[target].name, *classified[target].aliases):
                    terms[normalized_label(term)].add(target)
            for term, targets in sorted(terms.items()):
                if term == label:
                    continue
                alias_id = _identity("source-alias", source_kind, group, term)
                nodes.append(IndexNode(alias_id, term, kind, source="l1-build:source-alias-v1"))
                links.extend(HardLink(_identity("hardlink", alias_id, target), alias_id, "concept", target)
                             for target in sorted(targets))
                for first, second in ((identifier, alias_id), (alias_id, identifier)):
                    edges.append(ExplorationEdge(_identity("equivalent", first, second), first, second,
                                                 "equivalent", source="l1-build:source-alias-v1"))
        # Existing explicit declarations plus exact labels justify navigation
        # equivalence, without merging either source identity or any L2 record.
        for target, _ in members:
            for original_id in sorted(concept_nodes[target]):
                original_node = original_nodes[original_id]
                if (original_id == identifier or original_node.kind != kind
                        or normalized_label(original_node.label) != label):
                    continue
                for first, second in ((identifier, original_id), (original_id, identifier)):
                    edges.append(ExplorationEdge(_identity("equivalent", first, second), first, second,
                                                 "equivalent", source="l1-build:exact-source-kind-v1"))

    action_audit = None
    if automatic:
        from .action_index import build_action_index
        action_result = build_action_index(store, catalog=catalog, main_extraction=main_extraction,
                                           main_review=main_review, action_workers=action_workers,
                                           packet_profile=packet_profile)
        nodes.extend(action_result.index_nodes)
        links.extend(action_result.hardlinks)
        action_audit = action_result.audit

    specifications = tuple(relations)
    known_nodes = {row.id: row for row in [*store.index_nodes(), *nodes]}
    relation_ids = set()
    for spec in specifications:
        if not isinstance(spec, RelationSpec):
            raise ValueError("relations require RelationSpec records")
        spec.__post_init__()
        if spec.node.id in relation_ids:
            raise ValueError("Relation specifications must have unique L1 node IDs")
        relation_ids.add(spec.node.id)
        if spec.node.id in known_nodes and known_nodes[spec.node.id] != spec.node:
            raise ValueError("Relation identity conflicts with an existing L1 node")
        known_nodes[spec.node.id] = spec.node
    for spec in specifications:
        structure = spec.node.structure
        for participant in structure["participants"]:
            target = known_nodes.get(participant["node_id"])
            if target is None:
                raise ValueError("Relation participant refers to a missing L1 node")
            if spec.node.kind == "meta_relation" and target.kind not in {"relation", "meta_relation"}:
                raise ValueError("Meta relation participants must be relation nodes")
        nodes.append(spec.node)
        for target in spec.concept_ids:
            if target not in concepts:
                raise ValueError("Relation hardlink refers to a missing L2 Concept")
            links.append(HardLink(_identity("hardlink", spec.node.id, target), spec.node.id, "concept", target))

    occurrences = defaultdict(list)
    for identifier, concept in sorted(concepts.items()):
        annotation = classified.get(identifier)
        if annotation is not None and annotation.kind in _MECHANICAL_KINDS:
            continue
        occurrences[normalized_label(concept.name)].append(identifier)
    candidates = []
    for label, identifiers in sorted(occurrences.items()):
        candidates.append({"id": _identity("pattern-candidate", label), "label": label,
                           "concept_ids": identifiers, "count": len(identifiers), "total_concepts": total,
                           "concepts": [asdict(concepts[identifier]) for identifier in identifiers]})
    decisions, model_calls, review_batches, review_budget = [], 0, [], None
    if candidates and main_review is not None:
        if not callable(getattr(main_review, "request", None)):
            raise ValueError("main_review must expose request(payload)")
        batches, review_budget = _pattern_batches(candidates, main_review)
        grouped_decisions = defaultdict(list)
        for batch in batches:
            payload = _pattern_payload(batch)
            value = main_review.request(deepcopy(payload))
            model_calls += 1
            batch_decisions = _pattern_decisions(value, {row["id"] for row in batch})
            for decision in batch_decisions:
                grouped_decisions[decision["candidate_id"]].append(decision)
            review_batches.append({
                "call": model_calls, "payload_chars": _payload_size(batch),
                "candidates": [{"candidate_id": row["id"], "concept_ids": list(row["concept_ids"]),
                                "context_batch": dict(row["context_batch"])} for row in batch],
                "decisions": batch_decisions})
        expected = {row["id"]: row for row in candidates}
        for candidate in candidates:
            rows = grouped_decisions[candidate["id"]]
            approved = all(row["reusable"] for row in rows)
            reason = (rows[0]["reason"] if len(rows) == 1 else
                      f"All {len(rows)} source context batches approved." if approved else
                      f"Not approved in {sum(not row['reusable'] for row in rows)} of {len(rows)} source context batches.")
            decisions.append({"candidate_id": candidate["id"], "reusable": approved, "reason": reason})
        for decision in decisions:
            if not decision["reusable"]:
                continue
            candidate = expected[decision["candidate_id"]]
            identifier = _identity("explanation-pattern", candidate["label"])
            nodes.append(IndexNode(identifier, candidate["label"], "explanation_pattern",
                                   source="l1-build:main-review-approved-v1"))
            links.extend(HardLink(_identity("hardlink", identifier, target), identifier, "concept", target)
                         for target in candidate["concept_ids"])

    relation_audit = None
    if automatic or automatic_relations or specifications or any(node.kind in {'relation', 'meta_relation'} for node in store.index_nodes()):
        from .relation_index import build_relation_index
        relation_result = build_relation_index(store, index_nodes=nodes, hardlinks=links,
                                               main_extraction=main_extraction, main_review=main_review,
                                               automatic=automatic or automatic_relations,
                                               relation_workers=action_workers,
                                               packet_profile=packet_profile)
        nodes = list({node.id: node for node in [*nodes, *relation_result.index_nodes]}.values())
        edges = list({edge.id: edge for edge in [*edges, *relation_result.exploration_edges]}.values())
        # Preserve original IDs when an identical hardlink was already planned.
        links = list({(link.abstract_id, link.target_kind, link.target_id): link
                      for link in [*relation_result.hardlinks, *links]}.values())
        relation_audit = relation_result.audit
    if _l2_digest(store) != source_l2_digest:
        raise ValueError("L2 changed while the index plan was being built")
    audit = {"source_l2_sha256": source_l2_digest,
             "concept_count": total, "frequency_denominator": "all_l2_concept_records",
             "frequency_rule": "diagnostic_only_no_eligibility_threshold",
             "pattern_selection_contract": _PATTERN_SELECTION_CONTRACT,
             "matching": "NFC whitespace-normalized case-sensitive exact equality",
             "classified_concepts": len(classified), "unclassified_concept_ids": sorted(set(concepts) - set(classified)),
             "source_classifications": [json.loads(json.dumps(asdict(classified[key]), ensure_ascii=False))
                                        for key in sorted(classified)],
             "mechanical_group_count": len(groups), "relation_specs": len(specifications),
             "relation_status": (relation_audit['status'] if automatic or automatic_relations else
                                 "explicit_structures_only" if specifications else "source_relation_structure_unavailable"),
             "relation_index": relation_audit,
             "action_index": action_audit,
             "identity_constraints": identity_audit,
             "pattern_candidates": [{key: value for key, value in row.items() if key != "concepts"} for row in candidates],
             "pattern_decisions": decisions, "pattern_review_pending": bool(candidates and main_review is None),
             "pattern_review_aggregation": "all_context_batches_must_approve",
             "pattern_review_payload_budget_chars": review_budget, "pattern_review_batches": review_batches,
             "pattern_model_calls": model_calls,
             "model_calls": model_calls + (0 if action_audit is None else action_audit['model_calls'])
                            + (0 if relation_audit is None else
                                             relation_audit['planner_calls'] + relation_audit['reviewer_calls']),
             "existing_l1_preserved": True, "l2_modified": False,
             "limitations": ["Legacy thing nodes do not distinguish entities from topics.",
                             "Free text is not mechanically converted into structured relations.",
                             "Same normalized names may refer to different entities; source group IDs take precedence."]}
    # A valid negative verdict excludes that proposal, rather than failing the
    # source import. Keep warning counts separate from source coverage and
    # from any claim of semantic completeness, even when every model says yes.
    warning_counts = {
        'action_rejections': sum(not row['approved'] for batch in (action_audit or {}).get('batches', ())
                                 for row in batch.get('decisions', ())),
        'action_program_rejections': (action_audit or {}).get('program_rejection_count', 0),
        'action_dependency_skips': sum(len((action_audit or {}).get(key, ())) for key in
                                       ('blocked_frame_candidate_ids', 'blocked_allocation_candidate_ids')),
        'relation_rejections': sum(not row['approved'] for batch in (relation_audit or {}).get('batches', ())
                                   for row in batch.get('decisions', ())),
        'relation_dependency_skips': len((relation_audit or {}).get('dependency_rejections', ())),
        'pattern_rejections': sum(not row['reusable'] for row in decisions),
    }
    warnings = sum(warning_counts.values())
    audit.update(review_warning_counts=warning_counts, review_warning_count=warnings,
                 review_status='completed_with_warnings' if warnings else 'completed',
                 semantic_completeness_verified=False)
    if warnings:
        from packages.plugins.memory.src.tei_memory.log import event
        event('memory.index_review_warnings', warning_count=warnings, **warning_counts)
    # Two source Concepts can share one original abstract node; duplicate exact
    # equivalence edges must still be emitted only once.
    edges = list({row.id: row for row in edges}.values())
    guard = (None if identity_rules is None else lambda: identity_constraints.publication_guard(
        base_versions=identity_rules.base_versions, expected_revision=identity_rules.revision))
    return IndexBuildPlan(tuple(nodes), tuple(edges), tuple(links), audit, guard)
