"""Small, record-grounded L2 -> L1 experiment contract.

One proposal and one independent item review. Source records are transmitted
once in full; item citations and program-owned link provenance provide trace-
ability, not field completeness or a separate semantic verdict for each link.
The research proposal/review contracts remain independent and unchanged.
"""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
import json
from uuid import NAMESPACE_URL, uuid5

from .answer_growth import digest
from . import l1_propose as research
from .l1_grounding import SOURCE_FIELDS, expand_source_units
from .l1_review import review_parts, _part, _render_findings
from .types import STRUCTURED_INDEX_KINDS

PROPOSE_CONTRACT = CONTRACT = 'l1-simple-propose-v3'
PROPOSE_REQUEST_CONTRACT = REQUEST_CONTRACT = 'sennmem-l1-simple-propose-request-v3'
REVIEW_CONTRACT = 'l1-simple-review-v3'
REVIEW_REQUEST_CONTRACT = 'sennmem-l1-simple-review-request-v3'
GROUNDING_CONTRACT = 'sennmem-l1-simple-grounding-v2'
PROPOSAL_SOURCE = 'l1_simple_proposal'
TASK = 'l1_simple_propose'
MAX_ITEMS, NEW_REFS, LINKS = research.MAX_ITEMS, research.NEW_REFS, research.LINKS
NameMatcher = research.NameMatcher
candidate_ids = research.candidate_ids
request_tokens = research.request_tokens
tier0_findings = research.tier0_findings
LINK_FIELDS = ('episodes', 'concepts', *LINKS)
REQUEST_FIELDS = (*research.REQUEST_FIELDS, 'source_records')
REVIEW_REQUEST_FIELDS = ('task', 'contract', 'window', 'proposal_request_sha256',
                         'reply_sha256', 'items', 'prompt', 'output_signature', 'data', 'schema')

PROPOSE_PROMPT = PROMPT = """\
Build simple reusable entry points (L1) for navigating the complete supplied memory records (L2).
Read DATA.episodes, concepts and associations. nodes defines existing L1 nodes; a title is a shared form of address. A concept's nodes names its existing owners. Reuse fitting definitions. Use Japanese labels/descriptions; preserve names' spelling.
Choose distinct useful navigation, not a retelling of every fact. Prefer subjectless, nameless actions linked to L2 instances. Concrete actors, roles and details remain recoverable in L2; do not duplicate them automatically. Structured relations require distinct role/direction navigation; meta-relations and explanation patterns need value beyond existing routes. No kind or node count is a target. Avoid duplicate routes.
Abstract definitions generalize beyond concrete participants. Preserve negation, conditions and uncertainty. Self-reported roles, intentions and predictions remain attributed claims, not established facts. Do not infer motivation or causal justification from adjacent statements.
Source-supported proposing, promising and urging are actions; index the communication without asserting that its content occurred or succeeded.
Cite sufficient source record refs in sources. Link each entry to relevant Episodes and Concepts; who/where/when/why/equivalent/opposite link L1 nodes only when supported. Co-occurrence proves neither causation, equivalence nor opposition. No frequency threshold or per-node hardlink limit applies.
Each Episode must be linked or listed in uncovered with a reason; this is assignment accounting, not fact completeness. At most 48 items; leave unhandled Episodes uncovered. Do not invent L2 facts. Output only the requested JSON."""

PROPOSE_SIGNATURE = SIGNATURE = """\
{"items": Item[] (at most 48), "uncovered": {"episode": E, "reason": string}[]}
Item = {"ref": "a1".."a48", "kind": "action"|"person"|"thing"|"explanation_pattern", "label": string, "description": string, "sources": R[] (nonempty), ...Links}
     | {"ref": "a1".."a48", "kind": "relation"|"meta_relation", "label": string, "description": string, "direction": "directed"|"undirected", "participants": {"node": N, "role": string}[] (at least 2), "sources": R[] (nonempty), ...Links}
     | {"ref": an existing "nN", "sources": R[] (nonempty), ...Links}
Links, optional: "episodes": E[], "concepts": C[], "who": N[], "where": N[], "when": N[], "why": N[], "equivalent": N[], "opposite": N[]
E/C are supplied episode/concept refs; N is a supplied node or a new item ref defined in this reply; R is a supplied episode, concept or association ref."""

REVIEW_PROMPT = """\
Independently review DATA.proposal against complete L2 records and existing DATA.nodes. aN are new nodes; nN are additions to existing nodes. DATA.findings are warnings, not verdicts. Give every item one verdict.
Approve accurate, useful navigation. Prefer reusable actions for ordinary events; structured relations need distinct role/direction navigation, and meta-relations or explanations need value beyond existing routes. Abstract definitions generalize; entities retain identity. Concrete actors and details may stay in linked L2; a generic entry need not repeat them. No frequency threshold, category quota or per-node hardlink limit applies.
Reject a redundant addition only when existing or retained approved nodes preserve its useful entry meaning and linked instances. Choose survivors together with required participants: rejecting a new participant also excludes dependent relations, whereas rejecting a navigation target only removes that edge. Do not remove the sole useful route merely to reduce node count.
Judge definitions, participants, every instance and navigation link. Preserve roles, direction, negation, conditions, uncertainty and attribution. Self-reports and predictions are not established facts. Adjacent statements alone do not justify motivation, causation, equivalence or opposition.
Approve source-supported communication acts, including proposing, promising and urging, without requiring their content to occur. Reject definitions that turn proposed or promised content into completed events.
Reject unsupported definitions or structural participants. For a sound definition, drop unsupported hardlinks/navigation links instead. Evidence must cite each retained Concept or an Association targeting it, and a record belonging to each retained Episode; proposer sources are suggestions. Keep reason to one sentence. You cannot create, rewrite or transfer nodes or links. This review does not certify fact completeness or every retrieval route. Output only the requested JSON."""

REVIEW_SIGNATURE = """\
{"verdicts": Verdict[] (exactly one per DATA.proposal item)}
Verdict = {"item": I, "approved": true, "evidence": R[] (nonempty), "reason": string, "drop": Links (optional)}
        | {"item": I, "approved": false, "evidence": R[], "reason": string}
Links, optional and only naming links the item has: "episodes": E[], "concepts": C[], "who": N[], "where": N[], "when": N[], "why": N[], "equivalent": N[], "opposite": N[]
I must be a JSON string exactly matching the reviewed DATA.proposal item's "ref" value; never return the item object.
Examples of the item field only: {"item": "a1"} for "ref": "a1", or {"item": "n1"} for "ref": "n1".
R is a supplied episode, concept or association ref; E/C/N are the references used in the proposal."""


def _uuid(*parts):
    return str(uuid5(NAMESPACE_URL, json.dumps([PROPOSE_CONTRACT, *parts], ensure_ascii=False)))


def request_digest(request):
    return digest({key: request[key] for key in REQUEST_FIELDS})


def reply_schema(refs, source_records):
    refs = {key: {ref: table[ref] for ref in sorted(table, key=lambda value: (len(value), value))}
            for key, table in refs.items()}
    schema = research.reply_schema(refs, [])
    schema['required'] = ['items', 'uncovered']
    schema['properties'] = {key: schema['properties'][key] for key in schema['required']}
    schema['$defs']['source_record'] = {'enum': [row['record_ref'] for row in source_records]}
    for shape in schema['properties']['items']['items']['anyOf']:
        shape['required'] = [*shape['required'], 'sources']
        shape['properties']['sources'] = {'type': 'array', 'minItems': 1,
                                         'items': {'$ref': '#/$defs/source_record'}}
    return schema


def build_request(records, window, document, candidate_ids=(), *, base_sha256=None):
    # Reuse the lossless source projection and participant closure, never the
    # research output/grounding validator or its completeness contract.
    old = research.build_request(records, window, document, candidate_ids, base_sha256=base_sha256)
    data = {key: deepcopy(value) for key, value in old['data'].items()
            if key not in ('source_records', 'source_units', 'source_inventory_sha256')}
    data['contract'] = PROPOSE_REQUEST_CONTRACT
    request = {'task': TASK, 'contract': PROPOSE_CONTRACT, 'window': old['window'],
               'prompt': PROPOSE_PROMPT, 'output_signature': PROPOSE_SIGNATURE,
               'data': data, 'schema': reply_schema(old['refs'], old['data']['source_records']),
               'source_records': deepcopy(old['data']['source_records']),
               'refs': deepcopy(old['refs']), 'base_sha256': old['base_sha256']}
    request['request_sha256'] = request_digest(request)
    _records(request)
    return request


def _records(request):
    """Validate record closure using the existing lossless projection checker.

    Field selectors are synthesized locally for validation only; none are
    model output obligations or are included in simple requests/ledgers.
    """
    data = deepcopy(request['data'])
    data['contract'] = research.REQUEST_CONTRACT
    data['source_records'] = deepcopy(request['source_records'])
    typed = {row['ref']: row for kind in SOURCE_FIELDS for row in data[kind + 's']}
    expanded, records = [], []
    for metadata in data['source_records']:
        ref, kind = metadata['record_ref'], metadata['record_kind']
        if kind not in SOURCE_FIELDS or ref not in typed:
            raise ValueError('Source record registry points outside its semantic tables')
        fields = {field: typed[ref][field] for field in SOURCE_FIELDS[kind]}
        for field, value in fields.items():
            expanded.append({'ref': f'u{len(expanded) + 1}', **metadata, 'field': field,
                             'value': value if isinstance(value, str) else str(value)})
        records.append({'ref': ref, **{key: deepcopy(value) for key, value in metadata.items()
                                      if key != 'record_ref'}, 'fields': fields})
    data['source_units'] = [{key: row[key] for key in ('ref', 'record_ref', 'field')} for row in expanded]
    data['source_inventory_sha256'] = digest(expanded)
    if expand_source_units(data, request['refs']) != expanded:
        raise ValueError('Simple record source closure changed during validation')
    return records


def _check(request, reply):
    from packages.plugins.memory.src.tei_memory.codex_cli import _validate
    if (request.get('task') != TASK or request.get('contract') != PROPOSE_CONTRACT
            or request.get('prompt') != PROPOSE_PROMPT or request.get('output_signature') != PROPOSE_SIGNATURE
            or request.get('data', {}).get('contract') != PROPOSE_REQUEST_CONTRACT
            or request.get('request_sha256') != request_digest(request)):
        raise ValueError('Simple proposal request contract or hash does not match')
    records = _records(request)
    if request['schema'] != reply_schema(request['refs'], request['source_records']):
        raise ValueError('Simple proposal schema does not match its source references')
    _validate(reply, request['schema'], request['schema'])
    by_ref = {row['ref']: row for row in reply['items']}
    if len(by_ref) != len(reply['items']):
        raise ValueError('A reply item reference is used twice')
    for item in reply['items']:
        research._unique(item['sources'], 'sources', item['ref'])
        # Proposal citations are suggestions from the complete source packet.
        # Keep typed references and the source closure strict here, but judge
        # each retained link against the independent reviewer's evidence in
        # apply_review. Missing proposer locality remains visible in the ledger.
    return by_ref, records


def _locality(item, source_refs, records, drop=None):
    by_ref = {row['ref']: row for row in records}
    if any(ref not in by_ref for ref in source_refs):
        raise ValueError('An item cites an unknown source record')
    selected = [by_ref[ref] for ref in source_refs]
    contexts = {episode for row in selected for episode in row['episode_refs']}
    concepts = {row.get('concept_ref') for row in selected}
    drop = drop or {}
    for episode in set(item.get('episodes', ())) - set(drop.get('episodes', ())):
        if episode not in contexts:
            raise ValueError('An Episode hardlink lacks a local cited source record')
    for concept in set(item.get('concepts', ())) - set(drop.get('concepts', ())):
        if concept not in concepts:
            raise ValueError('A Concept hardlink lacks that Concept or Association source record')


def _ledger(request, records, items, links):
    return {'contract': GROUNDING_CONTRACT, 'window': request['window'],
            'request_sha256': request['request_sha256'], 'source_records': records,
            'source_records_sha256': digest(records), 'items': items, 'links': links,
            'coverage_semantics': 'episode_assignment_only', 'semantic_completeness_assessed': False,
            'semantic_status': 'not_reviewed',
            'provenance_semantics': 'record_locality_not_independent_link_verdicts'}


def _link_refs(link, source_refs, records):
    """The record-local subset for hardlinks; no inferred per-link proof."""
    by_ref = {row['ref']: row for row in records}
    if link['field'] == 'episodes':
        return [ref for ref in source_refs if link['target'] in by_ref[ref]['episode_refs']]
    if link['field'] == 'concepts':
        return [ref for ref in source_refs if by_ref[ref].get('concept_ref') == link['target']]
    return list(source_refs)


def compile_reply(request, reply, document):
    from .maintenance import _navigation
    by_ref, source_records = _check(request, reply)
    refs = request['refs']
    ids = {**refs['nodes'], **{ref: _uuid('node', request['request_sha256'], ref)
                             for ref in by_ref if ref in NEW_REFS}}

    def resolve(ref, owner):
        if ref not in ids:
            raise ValueError(f'Item {owner} points at {ref}, which this reply does not define')
        return ids[ref]

    hardlinks = {(row['abstract_id'], row['target_kind'], row['target_id']): row['id']
                 for row in document['hardlinks']}
    edges = {(row['source_id'], row['relation'], row['target_id']): row['id']
             for row in document['exploration_edges']}
    nodes, new_links, new_edges, compiled, provenance, ledger_items = [], [], [], [], [], []
    present, covered = {'hardlinks': 0, 'edges': 0}, defaultdict(list)
    for ref, item in by_ref.items():
        node_id, new = ids[ref], ref in NEW_REFS
        record = {'ref': ref, 'node_id': node_id, 'new': new, 'hardlinks': [], 'edges': [], 'depends_on': []}
        if new:
            node = {'id': node_id, 'label': item['label'], 'kind': item['kind'],
                    'description': item['description'], 'scope': '', 'source': PROPOSAL_SOURCE}
            if item['kind'] in STRUCTURED_INDEX_KINDS:
                node.update(direction=item['direction'], participants=[
                    {'node_id': resolve(part['node'], ref), 'role': part['role']}
                    for part in item['participants']])
                for part in item['participants']:
                    if part['node'] in NEW_REFS and part['node'] != ref:
                        record['depends_on'].append(part['node'])
                    provenance.append({'item': ref, 'node_id': node_id, 'field': 'participant',
                                       'target': part['node'], 'target_id': ids[part['node']],
                                       'role': part['role'], 'graph_id': node_id,
                                       'source_refs': list(item['sources']), 'status': 'proposed'})
            nodes.append(node)
        for field, kind in (('episodes', 'episode'), ('concepts', 'concept')):
            for target in research._unique(item.get(field, []), field, ref):
                target_id = refs[field][target]
                key = (node_id, kind, target_id)
                existing = hardlinks.get(key)
                link_id = existing or _uuid('hardlink', *key)
                if existing:
                    present['hardlinks'] += 1
                else:
                    hardlinks[key] = link_id
                    new_links.append({'id': link_id, 'abstract_id': node_id, 'target_kind': kind,
                                      'target_id': target_id})
                    record['hardlinks'].append(link_id)
                if field == 'episodes':
                    covered[target].append(ref)
                provenance.append({'item': ref, 'node_id': node_id, 'field': field, 'target': target,
                                   'target_kind': kind, 'target_id': target_id, 'role': '',
                                   'graph_id': link_id, 'source_refs': list(item['sources']), 'status': 'proposed'})
        for field, relation in LINKS.items():
            for target in research._unique(item.get(field, []), field, ref):
                if target == ref:
                    raise ValueError(f'Item {ref} points {field} at itself')
                target_id = resolve(target, ref)
                if target in NEW_REFS:
                    record['depends_on'].append(target)
                key = (node_id, relation, target_id)
                existing = edges.get(key)
                edge_id = existing or _uuid('edge', *key)
                if existing:
                    present['edges'] += 1
                else:
                    edges[key] = edge_id
                    new_edges.append({'id': edge_id, 'source_id': node_id, 'target_id': target_id,
                                      'relation': relation, 'weight': 1., 'confidence': 1.,
                                      'source': PROPOSAL_SOURCE, 'status': 'inferred'})
                    record['edges'].append(edge_id)
                provenance.append({'item': ref, 'node_id': node_id, 'field': field, 'target': target,
                                   'target_id': target_id, 'role': '', 'relation': relation,
                                   'graph_id': edge_id, 'source_refs': list(item['sources']), 'status': 'proposed'})
        if not new and not any(item.get(field) for field in LINK_FIELDS):
            raise ValueError(f'Reused node {ref} must add at least one link')
        record['depends_on'] = sorted(set(record['depends_on']))
        compiled.append(record)
        ledger_items.append({'item': ref, 'node_id': node_id, 'source_refs': list(item['sources']),
                             'reviewed_source_refs': [], 'status': 'proposed'})
    uncovered = [row['episode'] for row in reply['uncovered']]
    if len(set(uncovered)) != len(uncovered):
        raise ValueError('An Episode is listed as uncovered twice')
    for episode in refs['episodes']:
        if (episode in covered) == (episode in uncovered):
            raise ValueError(f'Episode {episode} must be linked by an item or uncovered, not both')
    _navigation({'index_nodes': [*document['index_nodes'], *nodes],
                 'exploration_edges': [*document['exploration_edges'], *new_edges],
                 'hardlinks': [*document['hardlinks'], *new_links]}, research._CombinedTargets(document, request))
    reason = f'Simple L1 window {request["window"]}, request {request["request_sha256"][:16]}'
    plan = {'operations': [{'operation': 'add', 'reason': reason, 'source_ids': [], 'nodes': nodes,
                            'remove_edge_ids': [], 'edges': new_edges, 'remove_hardlink_ids': [],
                            'hardlinks': new_links}], 'reason': reason}
    for link in provenance:
        link['source_refs'] = _link_refs(link, link['source_refs'], source_records)
    return {'plan': plan, 'items': compiled, 'present': present,
            'grounding': _ledger(request, source_records, ledger_items, provenance),
            'coverage': {'covered': dict(covered),
                         'uncovered': {row['episode']: row['reason'] for row in reply['uncovered']}}}


def review_schema(refs, reply, items, source_records):
    records = [row['record_ref'] for row in source_records]
    ordered = lambda values: sorted(values, key=lambda value: (len(value), value))
    nodes = [*ordered(refs['nodes']), *(item['ref'] for item in reply['items'] if item['ref'] in NEW_REFS)]
    array = lambda values: ({'type': 'array', 'items': {'enum': list(values)}} if values
                            else {'type': 'array', 'maxItems': 0})
    links = {'episodes': array(ordered(refs['episodes'])), 'concepts': array(ordered(refs['concepts'])),
             **{field: array(nodes) for field in LINKS}}
    common = {'item': {'enum': list(items)}, 'reason': {'type': 'string', 'minLength': 1}}
    required = ['item', 'approved', 'evidence', 'reason']
    approved = {'type': 'object', 'additionalProperties': False, 'required': required,
                'properties': {**common, 'approved': {'const': True, 'type': 'boolean'},
                               'evidence': {**array(records), 'minItems': 1},
                               'drop': {'type': 'object', 'additionalProperties': False, 'properties': links}}}
    rejected = {'type': 'object', 'additionalProperties': False, 'required': required,
                'properties': {**common, 'approved': {'const': False, 'type': 'boolean'},
                               'evidence': array(records)}}
    return {'type': 'object', 'additionalProperties': False, 'required': ['verdicts'],
            'properties': {'verdicts': {'type': 'array', 'maxItems': len(items),
                                        **({'items': {'anyOf': [approved, rejected]}} if items else {})}}}


def schema_fingerprints():
    """Representative schemas pin all output structure; per-request enums vary."""
    refs = {'episodes': {'e1': 'episode-id'}, 'concepts': {'c1': 'concept-id'}, 'nodes': {'n1': 'node-id'}}
    records = [{'record_ref': ref} for ref in ('e1', 'c1', 's1')]
    reply = {'items': [{'ref': 'a1'}]}
    return {'propose': digest(reply_schema(refs, records)),
            'review': digest(review_schema(refs, reply, ['a1'], records))}


def build_review_request(proposal_request, reply, findings, items=None):
    by_ref, _ = _check(proposal_request, reply)
    part = _part(by_ref, items)
    data = {**deepcopy(proposal_request['data']), 'contract': REVIEW_REQUEST_CONTRACT,
            'proposal': [deepcopy(by_ref[ref]) for ref in part],
            'findings': _render_findings(findings, by_ref, part),
            'uncovered': deepcopy(reply['uncovered'])}
    request = {'task': 'l1_simple_review', 'contract': REVIEW_CONTRACT, 'window': proposal_request['window'],
               'proposal_request_sha256': proposal_request['request_sha256'], 'reply_sha256': digest(reply),
               'items': part, 'prompt': REVIEW_PROMPT, 'output_signature': REVIEW_SIGNATURE, 'data': data,
               'schema': review_schema(proposal_request['refs'], reply, part, proposal_request['source_records'])}
    request['request_sha256'] = digest({key: request[key] for key in REVIEW_REQUEST_FIELDS})
    return request


def apply_review(proposal_request, reply, reviews, document):
    from packages.plugins.memory.src.tei_memory.codex_cli import _validate
    from .maintenance import _navigation
    compiled = compile_reply(proposal_request, reply, document)
    by_ref, records = _check(proposal_request, reply)
    if not reviews:
        raise ValueError('Every simple proposal requires its independent review')
    if not by_ref and len(reviews) != 1:
        raise ValueError('An empty simple proposal requires exactly one independent review')
    verdicts = {}
    for request, answer in reviews:
        expected = build_review_request(proposal_request, reply, request['data'].get('findings', []), request['items'])
        if request != expected:
            raise ValueError('Simple review request does not match its bound proposal')
        _validate(answer, request['schema'], request['schema'])
        seen = [row['item'] for row in answer['verdicts']]
        if len(set(seen)) != len(seen) or set(seen) != set(request['items']):
            raise ValueError('Each simple proposal item needs exactly one verdict')
        for row in answer['verdicts']:
            ref, evidence = row['item'], row['evidence']
            if ref in verdicts:
                raise ValueError('A simple proposal item is reviewed more than once')
            research._unique(evidence, 'review evidence', ref)
            item, drop = by_ref[ref], row.get('drop', {})
            for field, targets in drop.items():
                research._unique(targets, 'drop', ref)
                if not set(targets) <= set(item.get(field, ())):
                    raise ValueError('A review drops a link the item does not have')
            if row['approved']:
                _locality(item, evidence, records, drop)
                if ref not in NEW_REFS and all(set(item.get(field, ())) <= set(drop.get(field, ()))
                                               for field in LINK_FIELDS):
                    raise ValueError('A reused item whose every link is dropped must be rejected')
            verdicts[ref] = row
    if set(verdicts) != set(by_ref):
        raise ValueError('Every simple proposal item must be reviewed exactly once')
    status = {ref: 'approved' if row['approved'] else 'rejected' for ref, row in verdicts.items()}
    removed = {ref for ref in by_ref if ref in NEW_REFS and status[ref] != 'approved'}
    while True:
        dependent = {ref for ref, item in by_ref.items() if status[ref] == 'approved'
                     and any(part['node'] in removed for part in item.get('participants', ()))}
        if not dependent:
            break
        removed.update(dependent)
        status.update({ref: 'excluded_by_dependency' for ref in dependent})
    ids = {**proposal_request['refs']['nodes'], **{row['ref']: row['node_id'] for row in compiled['items']}}
    excluded, audit, covered = set(), [], defaultdict(list)
    grounding = deepcopy(compiled['grounding'])
    for entry in grounding['items']:
        ref = entry['item']
        entry.update(status=status[ref], reviewed_source_refs=list(verdicts[ref]['evidence']))
    for ref, item in by_ref.items():
        verdict = verdicts[ref]
        audit.append({'ref': ref, 'node_id': ids[ref], 'new': ref in NEW_REFS, 'status': status[ref],
                      'reason': verdict['reason'], 'evidence': list(verdict['evidence']),
                      'dropped': [], 'excluded_by_dependency': []})
    audit_by_ref = {row['ref']: row for row in audit}
    for link in grounding['links']:
        ref, field, target = link['item'], link['field'], link['target']
        verdict = verdicts[ref]
        link_status = ('retained' if status[ref] == 'approved' else status[ref])
        if link_status == 'retained' and target in verdict.get('drop', {}).get(field, []):
            link_status = 'dropped'
            audit_by_ref[ref]['dropped'].append({'field': field, 'target': target})
        if link_status == 'retained' and field in LINKS and target in removed:
            link_status = 'excluded_by_dependency'
            audit_by_ref[ref]['excluded_by_dependency'].append({'field': field, 'target': target})
        link['status'] = link_status
        link['reviewed_source_refs'] = _link_refs(link, verdict['evidence'], records)
        if link_status != 'retained' and field != 'participant':
            excluded.add(link['graph_id'])
        if link_status == 'retained' and field == 'episodes':
            covered[target].append(ref)
    add = compiled['plan']['operations'][0]
    survivors = {ids[ref] for ref in by_ref if status[ref] == 'approved' and ref in NEW_REFS}
    final = {**add, 'reason': f'Independently reviewed {add["reason"]}',
             'nodes': [row for row in add['nodes'] if row['id'] in survivors],
             'hardlinks': [row for row in add['hardlinks'] if row['id'] not in excluded],
             'edges': [row for row in add['edges'] if row['id'] not in excluded]}
    _navigation({'index_nodes': [*document['index_nodes'], *final['nodes']],
                 'exploration_edges': [*document['exploration_edges'], *final['edges']],
                 'hardlinks': [*document['hardlinks'], *final['hardlinks']]},
                research._CombinedTargets(document, proposal_request))
    refs_by_node = {ids[ref]: ref for ref in by_ref}
    warnings = [{'code': 'abstract_dead_end', 'item': refs_by_node[node]}
                for node in research.dead_ends(document, final, [row['id'] for row in final['nodes']])]
    counts = {value: sum(value == row for row in status.values())
              for value in ('approved', 'rejected', 'excluded_by_dependency')}
    counts.update(dropped_links=sum(len(row['dropped']) for row in audit),
                  excluded_links=sum(len(row['excluded_by_dependency']) for row in audit))
    grounding['semantic_status'] = 'model_reviewed_not_gold'
    operations = [final] if any(final[key] for key in ('nodes', 'hardlinks', 'edges')) else []
    return {'plan': {'operations': operations, 'reason': final['reason']}, 'items': audit, 'counts': counts,
            'present': compiled['present'], 'warnings': warnings, 'grounding': grounding,
            'coverage': {'covered': dict(covered),
                         'coverage_gap': [ref for ref in proposal_request['refs']['episodes']
                                          if ref in compiled['coverage']['covered'] and ref not in covered],
                         'uncovered': compiled['coverage']['uncovered']}}
