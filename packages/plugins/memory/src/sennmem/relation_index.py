"""Source-bound relation abstraction followed by exact L1 structural matching.

L2 co-occurrence never mechanically becomes a causal assertion. When the native
records lack structured relations, an explicit main_extraction call proposes
navigation abstractions and an independent main_review call adjudicates the
unchanged proposal against the same complete source packets. L2 is read only.
"""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from dataclasses import asdict, dataclass
import hashlib
import json
from threading import Event, Lock

from .types import EXPLORATION_RELATIONS, ExplorationEdge, HardLink, IndexNode
from ._build_spool import JsonSpool
from ._build_scheduler import ordered_spooled_map
from ._l2_model_input import (FACTS_PACKET_CONTRACT, relation_facts,
                              packet_profile as _packet_profile)


PLAN_PROMPT = (
    'Reconstruct useful abstract relations and relations between relations from only the supplied original '
    'L2 records. This is navigation abstraction, never creation or modification of concrete L2 facts. '
    'Co-occurrence or a mentions Association alone does not establish causation or another substantive relation. '
    'Return new_nodes, existing_link_allocations and edges. new_nodes use fresh response-local IDs, never '
    'existing or permanent IDs; the program assigns permanent identities. Every node_ref, source_ref and '
    'target_ref explicitly declares scope local or existing. Reuse visible existing definitions through '
    'existing references; never redeclare or edit them. Add new source support to an existing node only '
    'through an existing_link_allocation with its own evidence. Use visible abstract anchors, including '
    'Episode action anchors, as participants, with explicit semantic roles and direction. Local relation '
    'IDs may reference other local relations recursively, but references must form a DAG. Ordinary relations '
    'may use ordinary or structured abstract participants as the source warrants; meta_relation denotes a '
    'relationship between relations and all its participants must be relation or meta_relation nodes. '
    'Every proposed relation, hardlink allocation and exploration edge needs literal source quotations with '
    'record kind, record ID and field. Quotes must be exact substrings of supplied fields. Hardlinks target '
    'only supplied Concepts or Episodes. Exploration edges use only equivalent, opposite, Who, When, Why, Where '
    'and must be independently justified. Who and Where are valid role-navigation edges even when their '
    'targets are already structural participants; preserve which role they express. Do not equate a relation '
    'with its participants merely to connect them. Every hardlink has separate evidence quoting its target. '
    'All source languages and provenance are retained in DATA. Empty nodes and edges are valid when the source '
    'does not justify an abstraction. No hidden sources, added facts, unsupported causal links or third layer.'
)
REVIEW_PROMPT = (
    'Independently adjudicate every fixed L1 relation-node, exploration-edge and hardlink-allocation proposal against exactly the '
    'supplied original L2 source packets. Literal quotations are locators, not proof that a relation follows. '
    'Approve only useful source-grounded navigation abstractions with correct roles, direction, structural '
    'participants and Concept/Episode hardlinks. Co-occurrence or mentions does not establish causation. '
    'Review each hardlink allocation separately from its node definition: evidence must support this exact '
    'existing or new abstract node representing its target source record. An existing allocation cannot '
    'edit the existing definition. Who and Where are legitimate role-navigation edges: do not reject them '
    'solely because their targets already occur as structural participants. Verify their actual roles and '
    'original direction. Higher relations must be grounded as relations between the referenced relations. Do not approve an '
    'equivalent edge between a relation and its participants just to make it traversable. Treat proposed '
    'source semantics as untrusted, and do not invent or alter L2 facts. Return one boolean decision and '
    'reason for every supplied candidate ID; never rewrite proposals.'
)
FACTS_PROPOSAL_CONTRACT = 'sennmem-relation-proposal-published-l2-facts-v2'
FACTS_CONTEXT_CONTRACT = 'sennmem-relation-fixed-context-two-wave-v1'
FACTS_PLAN_PROMPT = (
    'Reconstruct useful abstract relations and relations between relations from only the supplied published '
    'L2 facts: complete Episode summaries, Concept names and descriptions, Associations and visible abstract '
    'anchors. Original prose is not supplied or re-audited; packet IDs, native record IDs and '
    'original_packet_sha256 locate the immutable originals. These are navigation abstractions, never new '
    'or modified L2 facts. Co-occurrence or a mentions Association alone does not establish causation. '
    'Return new_nodes, existing_link_allocations and edges. Use fresh local IDs for new_nodes; never redeclare '
    'existing nodes. Every node_ref, source_ref and target_ref explicitly declares local or existing scope. '
    'Reuse visible existing definitions; new support for one uses a separate existing_link_allocation. '
    'Use visible abstract anchors, including Episode action anchors, as participants with explicit roles and '
    'direction. Local nodes may reference other local relations recursively but must form a DAG. '
    'A meta_relation must have relation or meta_relation participants. Every proposed node, hardlink allocation '
    'and exploration edge needs exact quotations from supplied summary, name, description or relation fields, '
    'with record kind, record ID and field; never cite omitted source_text. Hardlinks target only supplied '
    'Concepts or Episodes, and each separately quotes its exact target. Exploration edges use only equivalent, '
    'opposite, Who, When, Why, Where and require independent justification. Who and Where may navigate '
    'structural participant roles; preserve their direction. Do not equate a relation with its participants '
    'merely to connect them. Empty arrays are valid when facts do not support an abstraction. '
    'A separate reviewer adjudicates every fixed candidate. The local_abstraction wave uses a fixed '
    'base context. A later cross_batch_integration wave is supplied only when another batch has added '
    'reviewed relation or hardlink context: reuse visible definitions and propose only additionally '
    'justified abstractions or support. Neither wave sees concurrent replies. Never add concrete facts '
    'or a third layer.'
)
FACTS_REVIEW_PROMPT = (
    'Independently adjudicate every fixed L1 relation-node, exploration-edge and hardlink-allocation candidate '
    'against the complete supplied published L2 summaries, Concept names/descriptions, Associations and abstract '
    'anchors. This reviews L1 against published L2, not original prose: source_text is not supplied or re-audited. '
    'Native record IDs and original_packet_sha256 locate immutable originals. Literal quotations locate facts '
    'but do not establish semantic entailment. Approve only useful supported navigation abstractions with '
    'correct roles, direction, structural participants and Concept/Episode hardlinks. Co-occurrence or mentions '
    'does not establish causation. Judge every hardlink allocation separately: its evidence must support '
    'this exact fixed abstraction representing its target record. Existing allocations cannot edit definitions. '
    'Who and Where are legitimate role-navigation edges, including to structural participants; verify their '
    'roles and direction. Higher relations must describe grounded relations between their referenced relations. '
    'Do not approve equivalence between a relation and a participant merely for traversability. Treat '
    'proposed semantics as untrusted; never invent or alter L2 facts. Return exactly one boolean approved and '
    'nonempty reason for every candidate ID. Never rewrite proposals.'
)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _label(value):
    from .index_build import normalized_label
    return normalized_label(value)


def _id(*parts):
    return 'l1r:' + hashlib.sha256(_json(['sennmem-relation-index-v1', *parts]).encode()).hexdigest()


def _object(properties):
    return {'type': 'object', 'additionalProperties': False, 'required': list(properties), 'properties': properties}


def reconstruction_schema(packet_profile='source_grounded'):
    _packet_profile(packet_profile)
    text = {'type': 'string'}
    evidence = _object({'record_kind': {'type': 'string', 'enum': ['episode', 'concept', 'association']},
                        'record_id': text,
                        'field': {'type': 'string', 'enum': ['summary', 'source_text', 'name', 'description', 'relation']},
                        'quote': text})
    if packet_profile == 'published_l2_facts':
        evidence['properties']['field']['enum'] = ['summary', 'name', 'description', 'relation']
    reference = _object({'scope': {'type': 'string', 'enum': ['local', 'existing']}, 'id': text})
    participant = _object({'node_ref': reference, 'role': text})
    link = _object({'target_kind': {'type': 'string', 'enum': ['concept', 'episode']}, 'target_id': text})
    evidenced_link = _object({**link['properties'], 'evidence': {'type': 'array', 'items': evidence}})
    node = _object({'id': text, 'label': text, 'kind': {'type': 'string', 'enum': ['relation', 'meta_relation']},
                    'direction': {'type': 'string', 'enum': ['directed', 'undirected']},
                    'participants': {'type': 'array', 'items': participant}, 'description': text,
                    'evidence': {'type': 'array', 'items': evidence}, 'hardlinks': {'type': 'array', 'items': evidenced_link}})
    allocation = _object({'id': text, 'node_ref': reference, 'hardlink': link,
                          'evidence': {'type': 'array', 'items': evidence}})
    edge = _object({'id': text, 'source_ref': reference, 'target_ref': reference,
                    'relation': {'type': 'string', 'enum': list(EXPLORATION_RELATIONS)},
                    'reason': text, 'evidence': {'type': 'array', 'items': evidence}})
    return _object({'new_nodes': {'type': 'array', 'items': node},
                    'existing_link_allocations': {'type': 'array', 'items': allocation},
                    'edges': {'type': 'array', 'items': edge}})


def review_schema():
    return _object({'decisions': {'type': 'array', 'items': _object({
        'candidate_id': {'type': 'string'}, 'approved': {'type': 'boolean'}, 'reason': {'type': 'string'}})}})


@dataclass(frozen=True)
class RelationIndexResult:
    index_nodes: tuple[IndexNode, ...]
    exploration_edges: tuple[ExplorationEdge, ...]
    hardlinks: tuple[HardLink, ...]
    audit: dict


def _backend_limit(model, default=200_000):
    value = getattr(model, 'request_max_chars', default)
    if type(value) is not int or value < 12_000:
        raise ValueError('Relation model request_max_chars must be an integer of at least 12000')
    return value


def _require_backend(model, purpose):
    if not callable(getattr(model, 'request', None)):
        raise ValueError(f'Automatic relation reconstruction requires explicit {purpose}.request')
    if hasattr(model, 'purpose') and model.purpose != purpose:
        raise ValueError(f'Relation reconstruction requires configured {purpose}; fallback is forbidden')


class _Canonical:
    def __init__(self, store, additions, added_links):
        originals = {node.id: node for node in store.index_nodes()}
        preferred = {node.id: node for node in additions}
        self.originals = {**originals, **preferred}
        self.original_links = [*store.hardlinks(), *added_links]
        self.nodes, self.links, self.edges = {}, {}, {}
        self.links_by_node, self.nodes_by_target = defaultdict(dict), defaultdict(set)
        self.link_order = {}
        self.edge_sources = defaultdict(set)
        self.mapping, self.anchors, self.used = {}, {}, set()
        self.canonical_sources = defaultdict(set)
        concept_preferred = defaultdict(set)
        for link in added_links:
            if link.abstract_id in preferred and preferred[link.abstract_id].kind not in {'relation', 'meta_relation'}:
                concept_preferred[(link.target_kind, link.target_id)].add(link.abstract_id)
        links_by_node = defaultdict(list)
        for link in self.original_links:
            links_by_node[link.abstract_id].append(link)
        for identifier, node in sorted(self.originals.items()):
            if node.kind in {'relation', 'meta_relation'}:
                continue
            preferred_matches = set()
            for link in links_by_node[identifier]:
                preferred_matches.update(concept_preferred[(link.target_kind, link.target_id)])
            if identifier in preferred:
                target = identifier
            elif len(preferred_matches) == 1:
                target = next(iter(preferred_matches))
            else:
                target = _id('anchor', node.kind, _label(node.label),
                             _label(node.description) if node.description.strip() else '')
            self.mapping[identifier] = target
            self.anchors.setdefault(target, preferred.get(target) or IndexNode(
                target, _label(node.label), node.kind, node.description,
                source='l1-relations:exact-source-anchor-v1'))
            self.canonical_sources[target].add(identifier)
        self.anchor_links = defaultdict(list)
        for link in self.original_links:
            if link.abstract_id in self.mapping:
                self.anchor_links[self.mapping[link.abstract_id]].append(link)
        self.fallback_concept_anchors = defaultdict(set)
        covered = {link.target_id for link in self.original_links
                   if link.target_kind == 'concept' and link.abstract_id in self.mapping}
        for concept in store.concepts():
            if concept.id in covered:
                continue
            target = _id('anchor', 'thing', _label(concept.name),
                         _label(concept.description) if concept.description.strip() else '')
            self.anchors.setdefault(target, IndexNode(target, _label(concept.name), 'thing', concept.description,
                                                       source='l1-relations:exact-source-concept-v1'))
            self.anchor_links[target].append(HardLink(_id('source-anchor-link', concept.id), target, 'concept', concept.id))
            self.fallback_concept_anchors[concept.id].add(target)
        self._pending = {identifier for identifier, node in self.originals.items()
                         if node.kind in {'relation', 'meta_relation'}}
        pending = {}
        for identifier in self._pending:
            structure = self.originals[identifier].structure
            if structure is None:
                raise ValueError('Existing relation lacks explicit participant structure')
            references = {row['node_id'] for row in structure['participants']}
            if not references <= self.originals.keys():
                raise ValueError('Existing relation structure has absent participants')
            pending[identifier] = references & self._pending
        while pending:
            leaves = sorted(identifier for identifier, refs in pending.items() if not refs)
            if not leaves:
                raise ValueError('Existing relation structures contain a cycle')
            for identifier in leaves:
                self._existing(identifier, set())
            pending = {identifier: refs - set(leaves) for identifier, refs in pending.items()
                       if identifier not in leaves}
        for link in self.original_links:
            if link.abstract_id in self.mapping and link.abstract_id in self._pending:
                self.link(self.mapping[link.abstract_id], link.target_kind, link.target_id)
        for edge in store.exploration_edges():
            if edge.source_id in self._pending or edge.target_id in self._pending:
                self.edge(self.mapping[edge.source_id], self.mapping[edge.target_id], edge.relation,
                          weight=edge.weight, confidence=edge.confidence, status=edge.status,
                          source_label='l1-relations:exact-source-structure-v1', provenance=edge.id)

    def _existing(self, identifier, active):
        if identifier in self.mapping:
            return self.mapping[identifier]
        if identifier in active or identifier not in self.originals:
            raise ValueError('Existing relation structure has cyclic or absent participants')
        node = self.originals[identifier]
        if node.kind not in {'relation', 'meta_relation'} or node.structure is None:
            raise ValueError('Existing relation lacks explicit participant structure')
        active = active | {identifier}
        participants = []
        for item in node.structure['participants']:
            reference = self._existing(item['node_id'], active)
            participants.append({'node_id': reference, 'role': item['role']})
        target = self.relation(node.label, node.kind, participants, node.structure['direction'],
                               node.structure['description'], 'l1-relations:exact-source-structure-v1')
        self.mapping[identifier] = target
        self.canonical_sources[target].add(identifier)
        return target

    def use(self, identifier):
        if identifier in self.anchors:
            self.used.add(identifier)
            self.nodes[identifier] = self.anchors[identifier]
            for link in self.anchor_links[identifier]:
                self.link(identifier, link.target_kind, link.target_id)
        elif identifier not in self.nodes:
            raise ValueError('Relation or edge refers to an unavailable canonical abstract node')

    def relation(self, label, kind, participants, direction, description, source):
        label = _label(label)
        participants = [{'node_id': row['node_id'], 'role': _label(row['role'])} for row in participants]
        if direction == 'undirected':
            participants.sort(key=lambda row: (row['role'], row['node_id']))
        # Conditions belong to the semantics too: equal labels/endpoints with
        # different descriptions must not be silently collapsed.
        semantic_description = _label(description) if description.strip() else ''
        signature = [kind, label, semantic_description, direction,
                     [[row['role'], row['node_id']] for row in participants]]
        identifier = _id('structure', signature)
        node = IndexNode.structured(identifier, label, kind, participants=participants,
                                    direction=direction, description=description, source=source)
        for participant in participants:
            target = self.anchors.get(participant['node_id']) or self.nodes.get(participant['node_id'])
            if target is None or (kind == 'meta_relation' and target.kind not in {'relation', 'meta_relation'}):
                raise ValueError('Relation kind and structural participant kinds disagree')
            self.use(target.id)
        self.nodes.setdefault(identifier, node)
        return identifier

    def link(self, node, kind, target):
        link = HardLink(_id('hardlink', node, kind, target), node, kind, target)
        self.links[(node, kind, target)] = link
        self.link_order.setdefault((node, kind, target), len(self.link_order))
        self.links_by_node[node][(kind, target)] = link
        self.nodes_by_target[(kind, target)].add(node)

    def edge(self, source, target, relation, *, weight=1., confidence=1., status='inferred',
             source_label=None, provenance=None):
        self.use(source)
        self.use(target)
        if relation in {'equivalent', 'opposite'}:
            source, target = sorted((source, target))
        key = source, target, relation
        origin = source_label or 'l1-relations:independently-reviewed-v1'
        self.edges.setdefault(key, ExplorationEdge(_id('edge', *key), source, target, relation,
                                                   weight, confidence, origin, status))
        identifier = self.edges[key].id
        if provenance is not None:
            self.edge_sources[identifier].add(provenance)
        return identifier

    def concept_anchors(self):
        result = defaultdict(set)
        for link in self.original_links:
            if link.target_kind == 'concept' and link.abstract_id in self.mapping:
                result[link.target_id].add(self.mapping[link.abstract_id])
        for identifier, anchors in self.fallback_concept_anchors.items():
            result[identifier].update(anchors)
        return result

    def episode_action_anchors(self):
        """Expose sourced action anchors even when they have no Concept link."""
        result = defaultdict(set)
        for link in self.original_links:
            target = self.mapping.get(link.abstract_id)
            if (link.target_kind == 'episode' and target in self.anchors
                    and self.anchors[target].kind == 'action'):
                result[link.target_id].add(target)
        return result


def _packet_sources(store, canonical, packet_profile='source_grounded'):
    _packet_profile(packet_profile)
    def project(packet):
        return relation_facts(packet) if packet_profile == 'published_l2_facts' else packet
    concept_ids = {row[0] for row in store._db.execute('SELECT id FROM concepts')}
    used = set()
    anchors = canonical.concept_anchors()
    action_anchors = canonical.episode_action_anchors()
    for episode_row in store._db.execute('SELECT * FROM episodes ORDER BY id'):
        episode = dict(episode_row)
        associations = [dict(row) for row in store._db.execute(
            'SELECT * FROM associations WHERE episode_id=? ORDER BY id', (episode['id'],))]
        identifiers = sorted({row['concept_id'] for row in associations})
        used.update(identifiers)
        anchor_ids = sorted({anchor for identifier in identifiers for anchor in anchors[identifier]}
                            | action_anchors[episode['id']])
        yield project({'packet_id': 'episode:' + episode['id'], 'episode': episode,
               'concepts': [asdict(store.get_concept(identifier)) for identifier in identifiers],
               'associations': associations,
               'abstract_anchors': [asdict(canonical.anchors[identifier]) for identifier in anchor_ids
                                    if identifier in canonical.anchors],
               'concept_anchors': {identifier: sorted(anchors[identifier]) for identifier in identifiers},
               'episode_action_anchors': sorted(action_anchors[episode['id']])})
    for identifier in sorted(concept_ids - used):
        yield project({'packet_id': 'concept:' + identifier, 'episode': None, 'concepts': [asdict(store.get_concept(identifier))],
               'associations': [], 'abstract_anchors': [asdict(canonical.anchors[anchor])
                    for anchor in sorted(anchors[identifier]) if anchor in canonical.anchors],
               'concept_anchors': {identifier: sorted(anchors[identifier])}, 'episode_action_anchors': []})


def _packet_batches(store, canonical, budget, packet_profile='source_grounded'):
    def packed():
        batch = []
        for packet in (_packet_sources(store, canonical) if packet_profile == 'source_grounded' else
                       _packet_sources(store, canonical, packet_profile)):
            if len(_json({'source_packets': [packet]})) > budget:
                raise ValueError('A complete source Episode packet exceeds the relation request bound; nothing was truncated')
            if batch and len(_json({'source_packets': [*batch, packet]})) > budget:
                yield batch
                batch = []
            batch.append(packet)
        if batch:
            yield batch
    return JsonSpool(packed())


def _source_lookup(packets):
    records = {}
    for packet in packets:
        rows = [('concept', row) for row in packet['concepts']] + [('association', row) for row in packet['associations']]
        if packet['episode'] is not None:
            rows.append(('episode', packet['episode']))
        for kind, row in rows:
            key = kind, row['id']
            if key in records and records[key] != row:
                raise ValueError('Source packets disagree on an original record')
            records[key] = row
    return records


def _evidence(rows, records):
    if not isinstance(rows, list) or not rows:
        raise ValueError('Relation proposals require nonempty literal source evidence')
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != {'record_kind', 'record_id', 'field', 'quote'}:
            raise ValueError('Relation evidence has an invalid locator contract')
        if any(not isinstance(row[key], str) or not row[key].strip() for key in row):
            raise ValueError('Relation evidence locators must be nonempty text')
        record = records.get((row['record_kind'], row['record_id']))
        allowed_fields = {'episode': {'summary', 'source_text'}, 'concept': {'name', 'description'},
                          'association': {'relation'}}
        if row['field'] not in allowed_fields.get(row['record_kind'], set()):
            raise ValueError('Relation evidence must cite a semantic source field, never an ID or source path')
        text = None if record is None else record.get(row['field'])
        if not isinstance(text, str) or row['quote'] not in text:
            raise ValueError('Relation evidence quote is absent from its supplied original source field')
        key = tuple(row[key] for key in ('record_kind', 'record_id', 'field', 'quote'))
        if key in seen:
            raise ValueError('Duplicate relation evidence locator')
        seen.add(key)


def _validate_legacy_proposal(value, packets, canonical, visible_relations, relation_anchors=()):
    """Read-only validation of saved v1 replies, never the automatic writer path."""
    if not isinstance(value, dict) or set(value) != {'nodes', 'edges'}:
        raise ValueError('Relation reconstruction must return only nodes and edges')
    if (not isinstance(value['nodes'], list) or not isinstance(value['edges'], list)
            or len(value['nodes']) > 128 or len(value['edges']) > 256):
        raise ValueError('Relation proposal arrays exceed the bounded contract')
    records = _source_lookup(packets)
    anchors = {row['id']: IndexNode(**row) for packet in packets for row in packet['abstract_anchors']}
    anchors.update({node.id: node for node in relation_anchors})
    visible = {**anchors, **{node.id: node for node in visible_relations}}
    local, edges = {}, set()
    for row in value['nodes']:
        if (not isinstance(row, dict) or set(row) != {'id', 'label', 'kind', 'direction', 'participants',
                                                     'description', 'evidence', 'hardlinks'}):
            raise ValueError('Invalid proposed relation node fields')
        if not isinstance(row['id'], str) or not row['id'].strip() or row['id'] in visible or row['id'] in local:
            raise ValueError('Proposed relation IDs must be distinct response-local IDs')
        node = IndexNode.structured(row['id'], row['label'], row['kind'], participants=row['participants'],
                                   direction=row['direction'], description=row['description'],
                                   source='l1-relations:unreviewed-proposal')
        if node.kind not in {'relation', 'meta_relation'}:
            raise ValueError('Only relation and meta_relation nodes may be reconstructed')
        _evidence(row['evidence'], records)
        if not isinstance(row['hardlinks'], list) or not row['hardlinks']:
            raise ValueError('Proposed relation requires explicit source Concept/Episode hardlinks')
        targets = set()
        for target in row['hardlinks']:
            if not isinstance(target, dict) or set(target) != {'target_kind', 'target_id'}:
                raise ValueError('Invalid proposed relation hardlink fields')
            key = target['target_kind'], target['target_id']
            if key in targets or key[0] not in {'concept', 'episode'} or key not in records:
                raise ValueError('Proposed relation hardlink must identify a unique supplied Concept or Episode')
            targets.add(key)
        local[node.id] = node
    dependencies = {}
    for row in value['nodes']:
        node = local[row['id']]
        references = {item['node_id'] for item in node.structure['participants']}
        if not references <= visible.keys() | local.keys():
            raise ValueError('Relation participant is outside the visible source anchors and local relation nodes')
        kinds = {identifier: target.kind for identifier, target in {**visible, **local}.items()}
        if node.kind == 'meta_relation' and any(kinds[identifier] not in {'relation', 'meta_relation'} for identifier in references):
            raise ValueError('Meta relation participants must themselves be relations')
        dependencies[node.id] = references & local.keys()
    pending = {key: set(value) for key, value in dependencies.items()}
    order = []
    while pending:
        leaves = sorted(key for key, refs in pending.items() if not refs)
        if not leaves:
            raise ValueError('Proposed relation structures contain a cycle')
        order.extend(leaves)
        pending = {key: refs - set(leaves) for key, refs in pending.items() if key not in leaves}
    for row in value['edges']:
        if (not isinstance(row, dict) or set(row) != {'id', 'source_id', 'target_id', 'relation', 'reason', 'evidence'}
                or not isinstance(row['id'], str) or not row['id'].strip() or row['id'] in edges
                or not isinstance(row['reason'], str) or not row['reason'].strip()):
            raise ValueError('Invalid proposed exploration edge fields')
        if row['source_id'] not in visible.keys() | local.keys() or row['target_id'] not in visible.keys() | local.keys():
            raise ValueError('Proposed exploration edge endpoint is not visible')
        ExplorationEdge(row['id'], row['source_id'], row['target_id'], row['relation'])
        _evidence(row['evidence'], records)
        edges.add(row['id'])
    return order


def _visible_nodes(packets, visible_relations, relation_anchors):
    anchors = {row['id']: IndexNode(**row) for packet in packets for row in packet['abstract_anchors']}
    return {**anchors, **{node.id: node for node in relation_anchors},
            **{node.id: node for node in visible_relations}}


def _reference(value, local, visible, *, existing_only=False):
    if (not isinstance(value, dict) or set(value) != {'scope', 'id'}
            or not isinstance(value['id'], str) or not value['id'].strip()
            or not isinstance(value['scope'], str) or value['scope'] not in {'local', 'existing'}):
        raise ValueError('Relation references require explicit local/existing scope and ID')
    if existing_only and value['scope'] != 'existing':
        raise ValueError('Existing link allocations must reference an existing visible node')
    available = visible if value['scope'] == 'existing' else local
    if value['id'] not in available:
        raise ValueError('Relation reference is outside its declared local/existing scope')
    return value['id']


def _validate_allocation(link, evidence, records):
    if not isinstance(link, dict) or set(link) != {'target_kind', 'target_id'}:
        raise ValueError('Invalid proposed relation hardlink fields')
    if not all(isinstance(link[key], str) and link[key].strip() for key in link):
        raise ValueError('Relation hardlink targets must be nonempty text')
    target = link['target_kind'], link['target_id']
    if target[0] not in {'concept', 'episode'} or target not in records:
        raise ValueError('Proposed relation hardlink must identify a supplied Concept or Episode')
    _evidence(evidence, records)
    if target not in {(row['record_kind'], row['record_id']) for row in evidence}:
        raise ValueError('Hardlink allocation evidence must directly quote its exact target record')
    return target


def _validate_v2_proposal(value, packets, canonical, visible_relations, relation_anchors=(), *, existing_ids=None):
    if (not isinstance(value, dict)
            or set(value) != {'new_nodes', 'existing_link_allocations', 'edges'}):
        raise ValueError('Relation reconstruction v2 requires new_nodes, existing_link_allocations and edges')
    limits = {'new_nodes': 128, 'existing_link_allocations': 256, 'edges': 256}
    if any(not isinstance(value[key], list) or len(value[key]) > limit for key, limit in limits.items()):
        raise ValueError('Relation proposal arrays exceed the bounded contract')
    records = _source_lookup(packets)
    visible = _visible_nodes(packets, visible_relations, relation_anchors)
    if existing_ids is None:
        existing_ids = canonical.originals.keys() | canonical.anchors.keys() | canonical.nodes.keys()
    local = {}
    for row in value['new_nodes']:
        if (not isinstance(row, dict) or set(row) != {'id', 'label', 'kind', 'direction', 'participants',
                                                     'description', 'evidence', 'hardlinks'}):
            raise ValueError('Invalid proposed new relation node fields')
        identifier = row['id']
        if (not isinstance(identifier, str) or not identifier.strip()
                or identifier in local or identifier in visible or identifier in existing_ids
                or identifier.startswith(('l1:', 'l1r:'))):
            raise ValueError('New relation IDs must be fresh response-local IDs, never existing/permanent IDs')
        if not isinstance(row['participants'], list):
            raise ValueError('Relation participants must be a list')
        participants = []
        for item in row['participants']:
            if not isinstance(item, dict) or set(item) != {'node_ref', 'role'}:
                raise ValueError('Relation participants require scoped node_ref and role')
            reference = item['node_ref']
            # Resolve after collecting all local IDs, allowing forward references.
            if not isinstance(reference, dict) or set(reference) != {'scope', 'id'}:
                raise ValueError('Relation references require explicit local/existing scope and ID')
            participants.append({'node_id': reference['id'], 'role': item['role']})
        node = IndexNode.structured(identifier, row['label'], row['kind'], participants=participants,
                                   direction=row['direction'], description=row['description'],
                                   source='l1-relations:unreviewed-proposal-v2')
        if node.kind not in {'relation', 'meta_relation'}:
            raise ValueError('Only relation and meta_relation nodes may be reconstructed')
        _evidence(row['evidence'], records)
        if not isinstance(row['hardlinks'], list) or not row['hardlinks']:
            raise ValueError('New relation requires explicit source Concept/Episode hardlinks')
        targets = set()
        for link in row['hardlinks']:
            if not isinstance(link, dict) or set(link) != {'target_kind', 'target_id', 'evidence'}:
                raise ValueError('New relation hardlinks require separate allocation evidence')
            target = _validate_allocation({key: link[key] for key in ('target_kind', 'target_id')},
                                          link['evidence'], records)
            if target in targets:
                raise ValueError('Duplicate hardlink allocation for a new relation')
            targets.add(target)
        local[identifier] = node
    dependencies = {}
    for row in value['new_nodes']:
        references = []
        for item in row['participants']:
            ref = item['node_ref'];identifier = _reference(ref, local, visible)
            references.append((ref['scope'], identifier))
            target = (local if ref['scope'] == 'local' else visible)[identifier]
            if row['kind'] == 'meta_relation' and target.kind not in {'relation', 'meta_relation'}:
                raise ValueError('Meta relation participants must themselves be relations')
        dependencies[row['id']] = {identifier for scope, identifier in references if scope == 'local'}
    pending, order = dependencies, []
    while pending:
        leaves = sorted(key for key, refs in pending.items() if not refs)
        if not leaves:
            raise ValueError('Proposed relation structures contain a cycle')
        order.extend(leaves)
        pending = {key: refs - set(leaves) for key, refs in pending.items() if key not in leaves}
    allocation_ids, allocations = set(), set()
    for row in value['existing_link_allocations']:
        if (not isinstance(row, dict) or set(row) != {'id', 'node_ref', 'hardlink', 'evidence'}
                or not isinstance(row['id'], str) or not row['id'].strip() or row['id'] in allocation_ids):
            raise ValueError('Existing link allocations cannot redefine nodes and require distinct local allocation IDs')
        identifier = _reference(row['node_ref'], local, visible, existing_only=True)
        target = _validate_allocation(row['hardlink'], row['evidence'], records)
        if (identifier, target) in allocations:
            raise ValueError('Duplicate existing-node hardlink allocation')
        allocation_ids.add(row['id']);allocations.add((identifier, target))
    edges = set()
    for row in value['edges']:
        if (not isinstance(row, dict) or set(row) != {'id', 'source_ref', 'target_ref', 'relation', 'reason', 'evidence'}
                or not isinstance(row['id'], str) or not row['id'].strip() or row['id'] in edges
                or not isinstance(row['reason'], str) or not row['reason'].strip()):
            raise ValueError('Invalid proposed exploration edge fields')
        source = _reference(row['source_ref'], local, visible)
        target = _reference(row['target_ref'], local, visible)
        ExplorationEdge(row['id'], source, target, row['relation'])
        _evidence(row['evidence'], records)
        edges.add(row['id'])
    return order


def _validate_proposal(value, packets, canonical, visible_relations, relation_anchors=()):
    """Explicit saved-reply validator supporting v1 diagnostics and v2 contracts.

    Automatic reconstruction calls the v2 validator directly; saved legacy replies
    cannot be silently upgraded or written through this compatibility function.
    """
    validator = _validate_legacy_proposal if isinstance(value, dict) and set(value) == {'nodes', 'edges'} else _validate_v2_proposal
    return validator(value, packets, canonical, visible_relations, relation_anchors)


def _candidate_ids(proposal):
    return (['node:' + row['id'] for row in proposal['new_nodes']]
            + ['edge:' + row['id'] for row in proposal['edges']]
            + [f"hardlink:new:{row['id']}:{index}" for row in proposal['new_nodes']
               for index, _ in enumerate(row['hardlinks'])]
            + ['hardlink:existing:' + row['id'] for row in proposal['existing_link_allocations']])


def _review_decisions(value, expected):
    if not isinstance(value, dict) or set(value) != {'decisions'} or not isinstance(value['decisions'], list):
        raise ValueError('Relation review must return only decisions')
    result = {}
    for row in value['decisions']:
        if (not isinstance(row, dict) or set(row) != {'candidate_id', 'approved', 'reason'}
                or not isinstance(row['candidate_id'], str) or row['candidate_id'] not in expected
                or row['candidate_id'] in result or type(row['approved']) is not bool
                or not isinstance(row['reason'], str) or not row['reason'].strip()):
            raise ValueError('Relation review decisions must be unique, exhaustive and boolean')
        result[row['candidate_id']] = dict(row)
    if set(result) != set(expected):
        raise ValueError('Relation review omitted a proposed node, edge or hardlink allocation')
    return result


def _review_size(payload):
    return len(_json({key: value for key, value in payload.items() if not key.startswith('_')}))


def _review_partitions(payload, limit):
    """Retain complete L2/context and the fixed local DAG for each candidate.

    Fitting requests keep their exact original journal identity. Oversized
    proposals are reviewed in candidate order, without rewriting any node,
    hardlink, edge or source packet. Dependency nodes are read-only context;
    only candidate_ids receive decisions on a given page.
    """
    if _review_size(payload) <= limit:
        return [payload]
    proposal = payload['proposal']
    nodes = {row['id']: row for row in proposal['new_nodes']}
    dependencies = {key: {item['node_ref']['id'] for item in row['participants']
                          if item['node_ref']['scope'] == 'local'} for key, row in nodes.items()}
    candidate_nodes = {'node:' + key: {key} for key in nodes}
    candidate_nodes.update({f'hardlink:new:{row["id"]}:{index}': {row['id']}
                            for row in proposal['new_nodes'] for index, _ in enumerate(row['hardlinks'])})
    candidate_nodes.update({'edge:' + row['id']: {row[key]['id'] for key in ('source_ref', 'target_ref')
                                                if row[key]['scope'] == 'local'}
                           for row in proposal['edges']})
    candidate_nodes.update({'hardlink:existing:' + row['id']: set()
                           for row in proposal['existing_link_allocations']})

    def packet(candidates):
        selected = set(candidates)
        local_ids = set().union(*(candidate_nodes[key] for key in candidates))
        pending = list(local_ids)
        while pending:
            for key in dependencies[pending.pop()] - local_ids:
                local_ids.add(key)
                pending.append(key)
        fixed = {'new_nodes': [row for row in proposal['new_nodes'] if row['id'] in local_ids],
                 'edges': [row for row in proposal['edges'] if 'edge:' + row['id'] in selected],
                 'existing_link_allocations': [row for row in proposal['existing_link_allocations']
                                               if 'hardlink:existing:' + row['id'] in selected]}
        return {**payload,
                '_system_prompt': payload['_system_prompt'] +
                    ' This is a dependency-closed review partition. The proposal contains unchanged '
                    'definitions of each selected candidate and all its local structural dependencies. '
                    'Dependency-only nodes and their hardlinks are read-only context. Return decisions '
                    'only for the supplied candidate_ids. The complete supplied L2 packets and existing '
                    'relation context remain available on every partition.',
                'review_scope': 'dependency-closed-candidate-partition-v1',
                'proposal': fixed, 'candidate_ids': candidates}

    partitions, selected = [], []
    for candidate in payload['candidate_ids']:
        proposed = packet([*selected, candidate])
        if _review_size(proposed) > limit:
            if selected:
                partitions.append(packet(selected))
            selected = [candidate]
            if _review_size(packet(selected)) > limit:
                raise ValueError('One complete relation review dependency closure exceeds the independent review bound; nothing was truncated')
        else:
            selected.append(candidate)
    if selected:
        partitions.append(packet(selected))
    return partitions


def _related_contexts(canonical, packets, number, total, budget, packet_profile='source_grounded'):
    """Page related navigation structures with complete dependency closures."""
    concept_ids = {row['id'] for packet in packets for row in packet['concepts']}
    episode_ids = {packet['episode']['id'] for packet in packets if packet['episode'] is not None}
    roots = {identifier for kind, targets in (('concept', concept_ids), ('episode', episode_ids))
             for target in targets for identifier in canonical.nodes_by_target[(kind, target)]
             if canonical.nodes[identifier].kind in {'relation', 'meta_relation'}}

    def context(selected):
        relation_ids = set(selected)
        while True:
            extra = {item['node_id'] for identifier in relation_ids
                     for item in canonical.nodes[identifier].structure['participants']
                     if canonical.nodes[item['node_id']].kind in {'relation', 'meta_relation'}}
            if extra <= relation_ids:
                break
            relation_ids.update(extra)
        relations = [canonical.nodes[identifier] for identifier in sorted(relation_ids)]
        anchors = [canonical.anchors[identifier] for identifier in sorted({
            item['node_id'] for node in relations for item in node.structure['participants']
            if item['node_id'] in canonical.anchors})]
        result = {'output_contract': 'sennmem-relation-proposal-v2',
                'batch': number, 'batch_count': total, 'source_packets': packets,
                'related_context_index': len(roots) + 1, 'related_context_count': len(roots) + 1,
                'existing_relations': [asdict(node) for node in relations],
                'existing_relation_anchors': [asdict(node) for node in anchors],
                'existing_relation_hardlinks': [asdict(link) for link in sorted(
                    (link for identifier in relation_ids for link in canonical.links_by_node[identifier].values()),
                    key=lambda link: canonical.link_order[(link.abstract_id, link.target_kind, link.target_id)])],
                'source_semantics': 'Original L2 records; Association mentions is not Concept-to-Concept causation.'}
        if packet_profile == 'published_l2_facts':
            result.update(output_contract=FACTS_PROPOSAL_CONTRACT, packet_profile=packet_profile,
                          packet_contract=FACTS_PACKET_CONTRACT, original_source_text_sent=False,
                          source_semantics='Published L2 facts; no original prose re-audit. Association mentions is not Concept-to-Concept causation.')
        return result

    contexts, selected = [], set()
    for root in sorted(roots):
        proposed = context(selected | {root})
        if len(_json(proposed)) > budget:
            if selected:
                contexts.append(context(selected))
            selected = {root}
            if len(_json(context(selected))) > budget:
                raise ValueError('One complete related relation dependency closure exceeds the request bound; nothing was truncated')
        else:
            selected.add(root)
    if selected or not contexts:
        contexts.append(context(selected))
    for index, value in enumerate(contexts, 1):
        value.update(related_context_index=index, related_context_count=len(contexts))
    return contexts


def _prepare_relation_context(context, packets, canonical, existing_ids, main_extraction, main_review,
                               reviewer_limit, packet_profile='source_grounded'):
    """Reconstruct/review one already-fixed context, with immutable ID checks."""
    visible_relations = [IndexNode(**row) for row in context['existing_relations']]
    relation_anchors = [IndexNode(**row) for row in context['existing_relation_anchors']]
    proposal = deepcopy(main_extraction.request({
        'task': 'reconstruct_l1_relations', **deepcopy(context),
        '_output_schema': reconstruction_schema(packet_profile),
        '_system_prompt': FACTS_PLAN_PROMPT if packet_profile == 'published_l2_facts' else PLAN_PROMPT}))
    order = _validate_v2_proposal(proposal, packets, canonical, visible_relations, relation_anchors,
                                  existing_ids=existing_ids)
    candidates = _candidate_ids(proposal)
    partitions = []
    if candidates:
        review_payload = {'task': 'review_l1_relation_abstractions', **deepcopy(context),
                          'proposal': deepcopy(proposal), 'candidate_ids': candidates,
                          '_output_schema': review_schema(),
                          '_system_prompt': FACTS_REVIEW_PROMPT if packet_profile == 'published_l2_facts' else REVIEW_PROMPT}
        partitions = _review_partitions(review_payload, reviewer_limit - 8_000)
        decisions = {}
        for partition in partitions:
            decisions.update(_review_decisions(main_review.request(deepcopy(partition)), partition['candidate_ids']))
        _review_decisions({'decisions': list(decisions.values())}, candidates)
    else:
        decisions = {}
    return proposal, order, candidates, decisions, partitions


def _prepared_relation_contexts(contexts, packets, canonical, main_extraction, main_review, reviewer_limit,
                                workers, packet_profile='source_grounded'):
    """Prepare fixed pages without queue-head blocking; merge in input order.

    All contexts were built before the first page, as in the serial contract.
    Other pages cannot change visible definitions or fresh-ID eligibility:
    their program-assigned IDs have the permanently forbidden l1/l1r prefixes.
    Only the caller merges results; no worker reads or writes the SQLite store.
    """
    existing_ids = frozenset(canonical.originals) | frozenset(canonical.anchors) | frozenset(canonical.nodes)
    stopped, metrics_lock = Event(), Lock()
    metrics = {'active': 0, 'worker_peak': 0, 'started_contexts': 0, 'completed_contexts': 0}
    first_batch = None
    def prepare(context):
        nonlocal first_batch
        with metrics_lock:
            if first_batch is None:
                first_batch = context['batch']
            metrics['active'] += 1
            metrics['started_contexts'] += 1
            metrics['worker_peak'] = max(metrics['worker_peak'], metrics['active'])
        try:
            result = _prepare_relation_context(context, context['source_packets'] if packets is None else packets,
                                                canonical, existing_ids,
                                                main_extraction, main_review, reviewer_limit, packet_profile)
            with metrics_lock:
                metrics['completed_contexts'] += 1
            return result
        finally:
            with metrics_lock:
                metrics['active'] -= 1
    try:
        if workers == 1:
            for context in contexts:
                yield context, prepare(context)
            return
        from packages.plugins.memory.src.tei_memory.log import event
        from packages.plugins.memory.src.tei_memory.model_dispatch import get_active_dispatch
        dispatch = get_active_dispatch()
        def progress(**fields):
            event('memory.relation_scheduler', relation_workers=workers, **fields)
        yield from ordered_spooled_map(contexts, prepare, workers=workers, prefix='sennmem-relation',
                                      progress=progress, stop_event=stopped,
                                      on_failure=dispatch.close if dispatch is not None else None)
    finally:
        from packages.plugins.memory.src.tei_memory.log import event
        event('memory.relation_workers_completed', batch=first_batch,
              context_count=len(contexts), relation_workers=workers,
              **{key: value for key, value in metrics.items() if key != 'active'})


def _context_signature(contexts):
    """Semantic context identity, independent of page boundaries and numbering."""
    fields = ('existing_relations', 'existing_relation_anchors', 'existing_relation_hardlinks')
    rows = {field: {} for field in fields}
    for context in contexts:
        for field in fields:
            for row in context[field]:
                prior = rows[field].setdefault(row['id'], row)
                if prior != row:
                    raise ValueError('Fixed relation context contains inconsistent definitions')
    return hashlib.sha256(_json({field: [values[key] for key in sorted(values)]
                                for field, values in rows.items()}).encode()).hexdigest()


def _relation_preparations(batches, canonical, main_extraction, main_review, planner_limit,
                           reviewer_limit, workers, packet_profile, node_origins, link_origins,
                           wave_audit):
    """Freeze each facts wave on disk before dispatch, without freezing all RAM.

    Source-grounded replay retains its original per-batch evolving context.
    Facts local abstraction is independent across the entire corpus. Exactly
    one later integration wave may see newly reviewed context from other batches;
    own-only changes and identical context never trigger another model call.
    """
    from packages.plugins.memory.src.tei_memory.log import event
    budget = min(planner_limit - 8_000, reviewer_limit - 32_000)
    if packet_profile != 'published_l2_facts':
        for number, packets in enumerate(batches, 1):
            contexts = _related_contexts(canonical, packets, number, len(batches), budget)
            event('memory.relation_preflight', batch=number, batch_count=len(batches),
                  context_count=len(contexts), relation_workers=workers,
                  logical_model_calls_min=len(contexts), logical_model_calls_max=2 * len(contexts))
            for context, prepared in _prepared_relation_contexts(
                    contexts, packets, canonical, main_extraction, main_review, reviewer_limit,
                    workers, packet_profile):
                yield number, packets, context, prepared
        return

    initial_signatures = {}
    for wave, phase in ((1, 'local_abstraction'), (2, 'cross_batch_integration')):
        selected_batches, context_changes = [], []
        def fixed_contexts():
            for number, packets in enumerate(batches, 1):
                contexts = _related_contexts(canonical, packets, number, len(batches), budget,
                                             packet_profile=packet_profile)
                signature = _context_signature(contexts)
                if wave == 1:
                    initial_signatures[number] = signature
                else:
                    if signature == initial_signatures[number]:
                        continue
                    # Keep all proposing batches: an identical definition or
                    # link also produced locally is no new cross-batch input.
                    # New own-only local relations cannot justify asking again.
                    cross_nodes = {row['id'] for context in contexts for row in context['existing_relations']
                                   if node_origins.get(row['id']) and not node_origins[row['id']] & {0, number}}
                    cross_links = {row['id'] for context in contexts for row in context['existing_relation_hardlinks']
                                   if link_origins.get(row['id']) and not link_origins[row['id']] & {0, number}}
                    if not (cross_nodes or cross_links):
                        continue
                    context_changes.append({'batch': number, 'previous_context_sha256': initial_signatures[number],
                                            'integration_context_sha256': signature,
                                            'new_cross_batch_relation_count': len(cross_nodes),
                                            'new_cross_batch_hardlink_count': len(cross_links)})
                selected_batches.append(number)
                for context in contexts:
                    yield {**context, 'context_contract': FACTS_CONTEXT_CONTRACT,
                           'reconstruction_wave': wave, 'reconstruction_phase': phase}
        # JsonSpool exhausts fixed_contexts before any worker or canonical merge.
        with JsonSpool(fixed_contexts()) as contexts:
            wave_audit.append({'wave': wave, 'phase': phase, 'batch_ids': selected_batches,
                               'context_count': len(contexts), 'context_changes': context_changes})
            event('memory.relation_wave_preflight', wave=wave, phase=phase,
                  batch_count=len(selected_batches), context_count=len(contexts),
                  relation_workers=workers, context_contract=FACTS_CONTEXT_CONTRACT,
                  logical_model_calls_min=len(contexts),
                  review_call_bound='one or more dependency-closed partitions per nonempty proposal')
            if not contexts:
                continue
            for context, prepared in _prepared_relation_contexts(
                    contexts, None, canonical, main_extraction, main_review, reviewer_limit,
                    workers, packet_profile):
                yield context['batch'], context['source_packets'], context, prepared


def build_relation_index(store, *, index_nodes=(), hardlinks=(), main_extraction=None,
                         main_review=None, automatic=False, relation_workers=1,
                         packet_profile='source_grounded'):
    """Canonicalize sourced structures; optionally reconstruct missing structures.

    source_grounded sends original native records including source_text;
    published_l2_facts sends their complete semantic fields without source prose,
    retaining original packet hashes. Both retain every Association and visible
    anchor. One oversized complete packet fails before any model call. L2 is
    never written or synthesized.
    """
    _packet_profile(packet_profile)
    facts = packet_profile == 'published_l2_facts'
    proposal_contract = FACTS_PROPOSAL_CONTRACT if facts else 'sennmem-relation-proposal-v2'
    reviewed_source = ('l1-relations:independently-reviewed-published-l2-facts-v2' if facts else
                       'l1-relations:independently-reviewed-v1')
    if type(automatic) is not bool:
        raise ValueError('automatic relation reconstruction must be a boolean')
    if type(relation_workers) is not int or not 1 <= relation_workers <= 128:
        raise ValueError('relation_workers must be an integer from 1 to 128')
    canonical = _Canonical(store, tuple(index_nodes), tuple(hardlinks))
    audits, planner_calls, reviewer_calls, dependency_rejections = [], 0, 0, []
    coverage = {'episodes': set(), 'concepts': set(), 'associations': set()}
    node_origins = {identifier: {0} for identifier in canonical.nodes}
    link_origins = {link.id: {0} for link in canonical.links.values()}
    wave_audit = []
    if automatic:
        _require_backend(main_extraction, 'main_extraction')
        _require_backend(main_review, 'main_review')
        planner_limit, reviewer_limit = _backend_limit(main_extraction), _backend_limit(main_review)
        budget = min(100_000, planner_limit - 16_000, reviewer_limit - 32_000)
        if budget <= 0:
            raise ValueError('Relation request bounds leave no room for complete source packets')
        packed = (_packet_batches(store, canonical, budget - 2_000, packet_profile) if facts else
                  _packet_batches(store, canonical, budget - 2_000))
        with packed as batches:
            for number, packets, context, prepared in _relation_preparations(
                    batches, canonical, main_extraction, main_review, planner_limit, reviewer_limit,
                    relation_workers, packet_profile, node_origins, link_origins, wave_audit):
                for packet in packets:
                    if packet['episode'] is not None:
                        coverage['episodes'].add(packet['episode']['id'])
                    coverage['concepts'].update(row['id'] for row in packet['concepts'])
                    coverage['associations'].update(row['id'] for row in packet['associations'])
                proposal, order, candidates, decisions, partitions = prepared
                planner_calls += 1
                if candidates:
                    reviewer_calls += len(partitions)
                local_rows = {row['id']: row for row in proposal['new_nodes']}
                local_mapping, edge_mapping, link_mapping, rejected = {}, {}, {}, set()
                def resolve(reference):
                    return local_mapping[reference['id']] if reference['scope'] == 'local' else reference['id']
                for identifier in order:
                    row = local_rows[identifier]
                    references = {item['node_ref']['id'] for item in row['participants']
                                  if item['node_ref']['scope'] == 'local'}
                    if not decisions['node:' + identifier]['approved'] or references & rejected:
                        rejected.add(identifier)
                        if decisions['node:' + identifier]['approved']:
                            dependency_rejections.append({'batch': number, 'candidate_id': 'node:' + identifier,
                                                          'reason': 'A structural dependency was not approved.'})
                        continue
                    participants = [{'node_id': resolve(item['node_ref']), 'role': item['role']}
                                    for item in row['participants']]
                    target = canonical.relation(row['label'], row['kind'], participants, row['direction'], row['description'],
                                                reviewed_source)
                    local_mapping[identifier] = target
                    for index, link in enumerate(row['hardlinks']):
                        candidate_id = f'hardlink:new:{identifier}:{index}'
                        if not decisions[candidate_id]['approved']:
                            continue
                        canonical.link(target, link['target_kind'], link['target_id'])
                        link_mapping[candidate_id] = canonical.links[(target, link['target_kind'], link['target_id'])].id
                for row in proposal['new_nodes']:
                    if row['id'] not in rejected:
                        continue
                    for index, _ in enumerate(row['hardlinks']):
                        candidate_id = f"hardlink:new:{row['id']}:{index}"
                        if decisions[candidate_id]['approved']:
                            dependency_rejections.append({'batch': number, 'candidate_id': candidate_id,
                                                          'reason': 'The new abstract node was not approved.'})
                for row in proposal['existing_link_allocations']:
                    candidate_id = 'hardlink:existing:' + row['id']
                    if not decisions[candidate_id]['approved']:
                        continue
                    target, link = resolve(row['node_ref']), row['hardlink']
                    canonical.use(target)
                    canonical.link(target, link['target_kind'], link['target_id'])
                    link_mapping[candidate_id] = canonical.links[(target, link['target_kind'], link['target_id'])].id
                for row in proposal['edges']:
                    references = {row[key]['id'] for key in ('source_ref', 'target_ref') if row[key]['scope'] == 'local'}
                    if not decisions['edge:' + row['id']]['approved'] or references & rejected:
                        if decisions['edge:' + row['id']]['approved']:
                            dependency_rejections.append({'batch': number, 'candidate_id': 'edge:' + row['id'],
                                                          'reason': 'An endpoint relation was not approved.'})
                        continue
                    source, target = resolve(row['source_ref']), resolve(row['target_ref'])
                    model_origin = (f'model:wave:{context["reconstruction_wave"]}:{number}' if facts else
                                    f'model:{number}')
                    edge_mapping[row['id']] = canonical.edge(
                        source, target, row['relation'],
                        provenance=f'{model_origin}:{context["related_context_index"]}:edge:{row["id"]}')
                for identifier in local_mapping.values():
                    node_origins.setdefault(identifier, set()).add(number)
                for identifier in link_mapping.values():
                    link_origins.setdefault(identifier, set()).add(number)
                audits.append({'batch': number, 'related_context_index': context['related_context_index'],
                               'related_context_count': context['related_context_count'], 'packet_ids': [packet['packet_id'] for packet in packets],
                               'source_sha256': hashlib.sha256(_json(context).encode()).hexdigest(),
                               'proposal': deepcopy(proposal), 'decisions': list(decisions.values()),
                               'canonical_ids': dict(local_mapping), 'canonical_edge_ids': edge_mapping,
                               'canonical_link_ids': link_mapping, 'candidate_ids': candidates,
                               'review_partitions': [{'candidate_ids': part['candidate_ids'],
                                                      'payload_chars': _review_size(part),
                                                      'request_sha256': hashlib.sha256(_json(part).encode()).hexdigest()}
                                                     for part in partitions],
                               'proposal_contract': proposal_contract,
                               **({key: context[key] for key in ('context_contract', 'reconstruction_wave',
                                                                'reconstruction_phase')} if facts else {})})
    relation_link_status = {}
    for node in canonical.nodes.values():
        if node.kind not in {'relation', 'meta_relation'}:
            continue
        count = len(canonical.links_by_node[node.id])
        relation_link_status[node.id] = {
            'has_direct_hardlinks': bool(count), 'direct_hardlink_count': count,
            'status': 'source_linked' if count else 'no_direct_l2_activation_target'}
    audit = {'automatic_reconstruction': automatic, 'proposal_contract': proposal_contract,
             'packet_profile': packet_profile, 'original_source_text_sent': not facts,
             'status': 'source_reconstruction_and_exact_matching_complete' if automatic else 'exact_existing_structures_only',
             'signature': 'kind + exact-normalized-label-and-description-semantics + direction + ordered-role/canonical-participant DAG',
             'planner_calls': planner_calls, 'reviewer_calls': reviewer_calls,
             'existing_relation_nodes': len(canonical._pending),
             'canonical_relation_nodes': sum(node.kind in {'relation', 'meta_relation'} for node in canonical.nodes.values()),
             'canonical_exploration_edges': len(canonical.edges),
             'canonical_edge_sources': {key: sorted(values) for key, values in canonical.edge_sources.items()},
             'canonical_relation_link_status': relation_link_status,
             'canonical_relations_without_direct_hardlinks': sum(not row['has_direct_hardlinks']
                                                                for row in relation_link_status.values()),
             'dependency_rejections': dependency_rejections, 'batches': audits,
             'source_coverage': {key: len(values) for key, values in coverage.items()},
             'l2_modified': False, 'source_records_truncated': False,
             'semantic_completeness_verified': False,
             'canonical_sources': {key: sorted(values) for key, values in canonical.canonical_sources.items() if key in canonical.nodes}}
    if facts:
        audit.update(context_contract=FACTS_CONTEXT_CONTRACT, context_waves=wave_audit,
                     integration_round_limit=1,
                     integration_rule='new visible reviewed relation or support from another source batch',
                     integration_completeness_verified=False)
    return RelationIndexResult(tuple(canonical.nodes.values()), tuple(canonical.edges.values()),
                               tuple(canonical.links.values()), audit)
