"""P4 batch review contract: one independent verdict per P3 proposal item.

The reviewer sees the same window DATA as the proposer, the proposal items
as references (proposers write no rationale), and the Tier 0 findings as
warnings. It approves or rejects each item and, when approving, may drop
individual links it finds unsupported. It cannot add or rewrite anything.

``apply_review`` turns the verdicts into the final additive plan. The
program excludes rejected items, structures whose participants did not
survive, dropped links and edges that point at a removed node, and records
each exclusion. Rejections and coverage gaps are normal results, never
rerolls; only malformed or inconsistent replies are invalid output.
"""
from __future__ import annotations

from collections import defaultdict

from .answer_growth import digest
from .l1_propose import (LINKS, MAX_ITEMS, NEW_REFS, _CombinedTargets, _array, _uuid, compile_reply, dead_ends,
                         request_digest, CONTRACT as PROPOSAL_CONTRACT, PROMPT as PROPOSAL_PROMPT,
                         REQUEST_CONTRACT as PROPOSAL_REQUEST_CONTRACT, SIGNATURE as PROPOSAL_SIGNATURE)
from .l1_grounding import (coverage_owners, review_properties, validate_grounding,
                           validate_coverage_verdicts, finalize_grounding, witness_key, expand_source_units)

TASK = 'l1_batch_review'
CONTRACT = 'l1-batch-review-v3'
REQUEST_CONTRACT = 'sennmem-l1-review-request-v3'
ABSTRACT_KINDS = frozenset({'action', 'relation', 'meta_relation', 'explanation_pattern'})
HARDLINK_FIELDS = (('episodes', 'episode', 'episodes'), ('concepts', 'concept', 'concepts'))
LINK_FIELDS = ('episodes', 'concepts', *LINKS)
WINDOW_FIELDS = ('association_default', 'episodes', 'concepts', 'nodes', 'associations',
                 'source_records', 'source_units', 'source_inventory_sha256')
ITEM_KEYS = ('ref', 'kind', 'label', 'description', 'direction', 'participants', *LINK_FIELDS)
FINDING_KEYS = {'language_violation': ('item', 'code', 'field', 'foreign_ratio', 'kana_free'),
                'proper_noun_in_abstraction': ('item', 'code', 'field', 'name'),
                'abstract_dead_end': ('item', 'code')}
REQUEST_FIELDS = ('task', 'contract', 'window', 'proposal_request_sha256', 'reply_sha256', 'items', 'prompt',
                  'output_signature', 'data', 'schema', 'coverage_units', 'witnesses')

PROMPT = """\
You independently review proposed additions to the abstract navigation layer (L1) over supplied memory records (L2).
DATA.episodes, DATA.concepts and DATA.nodes are exactly what the proposer saw: "nodes" on a concept names the L1 nodes it already belongs to, and a "title" node is a form of address shared by several people. DATA.proposal lists the items under review: an "aN" item defines a new node, an "nN" item adds links to that existing node. DATA.findings are automatic warnings about some items; weigh them, but they are neither verdicts nor complete.
DATA.source_records binds each record_ref to its original ID/hash and Episode context once. Each DATA.source_units entry selects one complete field in DATA.episodes, DATA.concepts or DATA.associations; that field is the unit's value. Every review part retains this full source inventory.
Give every item exactly one verdict, judged from DATA alone. Approve an item only if:
- its label, description and roles are accurate and Japanese, and an action carries no subject or name;
- a new action, relation, meta_relation or explanation_pattern still applies to other situations once participants are replaced by roles (generality "reusable"); a paraphrase of one episode is "episode_specific" and is rejected; person, thing and existing-node items use "n/a";
- for an existing node, its definition in DATA.nodes fits the linked records;
- each linked episode and concept instantiates it, and each who/where/when/why/equivalent/opposite target is right.
If an item is right but some of its links are not, approve it and list those links in "drop"; if the item itself is wrong, reject it. In "evidence" cite the episodes and concepts your verdict rests on; an approval cites at least one. Keep "reason" to one sentence. You cannot add or change anything.
Independently reconstruct the indexable meanings in every assigned DATA.coverage_units source field, using the full source inventory and DATA.coverage_proposal context, including uncovered episodes and empty proposals. Assess each proposed facet and every not_indexable/deferred justification; return one coverage_verdict per assigned unit. Reject incomplete or unjustified coverage and quote any missing facets directly from that field. Episode touch alone is not semantic coverage.
Return one witness_verdict for every DATA.witnesses link or participant. Exact quotes prove location, not entailment: check the abstraction's instance membership, participant roles/direction, conditions/negation/modality and navigation meaning. Co-occurrence alone cannot prove Why or equivalence. If an approved item has an unsupported link, reject its witness and drop the link. Reject an item whose structural participant is unsupported. Do not infer new L2 facts or rewrite a rejected proposal."""

SIGNATURE = """\
{"verdicts": Verdict[] (exactly one per DATA.proposal item), "coverage_verdicts": CoverageVerdict[], "witness_verdicts": WitnessVerdict[]}
Verdict = {"item": I, "approved": true, "generality": "reusable"|"n/a", "evidence": R[] (1 or more), "reason": string, "drop": Links (optional)}
        | {"item": I, "approved": false, "generality": "reusable"|"episode_specific"|"n/a", "evidence": R[], "reason": string}
Links, each optional and omitted when empty, naming only links the item has: "episodes": E[], "concepts": C[], "who": N[], "where": N[], "when": N[], "why": N[], "equivalent": N[], "opposite": N[]
CoverageVerdict = {"unit": U, "approved": boolean, "missing_facets": {"quote": nonempty exact substring, "description": string}[], "reason": string}, exactly one per DATA.coverage_units; approved implies no missing facets.
WitnessVerdict = {"witness": W, "approved": boolean, "reason": string}, exactly one per DATA.witnesses ref.
I = a "ref" of DATA.proposal; U = an assigned source unit ref; W = a witness ref; R = an "eN" of DATA.episodes or a "cN" of DATA.concepts; E, C, N = references as used in DATA.proposal"""


def _render_item(item):
    return {key: item[key] for key in ITEM_KEYS if key in item and item[key] != []}


def _dependencies(item):
    """New nodes an item points at, through participants or links."""
    targets = {part['node'] for part in item.get('participants', ())}
    targets.update(target for field in LINKS for target in item.get(field, ()))
    return {target for target in targets if target in NEW_REFS} - {item['ref']}


def review_parts(reply, limit=MAX_ITEMS):
    """Item refs grouped into review parts of at most ``limit`` items.

    Items connected by a dependency on a new node always share a part, so
    each part carries every definition its items need and every item is
    reviewed once. A connected group larger than ``limit`` cannot be split
    and fails instead of being truncated.
    """
    if type(limit) is not int or limit < 1:
        raise ValueError('The review part limit must be a positive integer')
    refs = [item['ref'] for item in reply['items']]
    parent = {ref: ref for ref in refs}

    def root(ref):
        while parent[ref] != ref:
            parent[ref] = parent[parent[ref]]
            ref = parent[ref]
        return ref
    for item in reply['items']:
        for target in _dependencies(item):
            if target in parent:
                parent[root(item['ref'])] = root(target)
    groups = defaultdict(list)
    for ref in refs:
        groups[root(ref)].append(ref)
    parts, current = [], []
    for group in groups.values():
        if len(group) > limit:
            raise ValueError(f'A dependency group of {len(group)} items exceeds the review part limit {limit}')
        if len(current) + len(group) > limit:
            parts.append(current)
            current = []
        current.extend(group)
    if current:
        parts.append(current)
    return [sorted(part, key=refs.index) for part in parts] or [[]]


def _numbered(table):
    """Refs of one table as they were numbered; a journaled request returns them sorted as text (c1, c10, c2)."""
    return sorted(table, key=lambda ref: (len(ref), ref))


def review_schema(refs, reply, items, coverage_units, witnesses):
    """Request-specific schema with mutually exclusive approval and rejection shapes."""
    defined = [item['ref'] for item in reply['items'] if item['ref'] in NEW_REFS]
    episodes, concepts = _numbered(refs['episodes']), _numbered(refs['concepts'])
    defs = {'record': {'enum': [*episodes, *concepts]},
            'text': {'type': 'string', 'minLength': 1}, 'episode': {'enum': episodes}}
    if items:
        defs['item'] = {'enum': list(items)}
    nodes = [*_numbered(refs['nodes']), *defined]
    if nodes:
        defs['node'] = {'enum': nodes}
    if concepts:
        defs['concept'] = {'enum': concepts}
    empty = {'type': 'array', 'maxItems': 0}
    links = {'episodes': _array({'$ref': '#/$defs/episode'}),
             'concepts': _array({'$ref': '#/$defs/concept'}) if concepts else empty,
             **{field: _array({'$ref': '#/$defs/node'}) if nodes else empty for field in LINKS}}
    common = {'item': {'$ref': '#/$defs/item'}, 'reason': {'$ref': '#/$defs/text'}}
    required = ['item', 'approved', 'generality', 'evidence', 'reason']
    approved = {'type': 'object', 'additionalProperties': False, 'required': required,
                'properties': {**common, 'approved': {'type': 'boolean', 'const': True},
                               'generality': {'enum': ['reusable', 'n/a']},
                               'evidence': {**_array({'$ref': '#/$defs/record'}), 'minItems': 1},
                               'drop': {'type': 'object', 'additionalProperties': False, 'properties': links}}}
    rejected = {'type': 'object', 'additionalProperties': False, 'required': required,
                'properties': {**common, 'approved': {'type': 'boolean', 'const': False},
                               'generality': {'enum': ['reusable', 'episode_specific', 'n/a']},
                               'evidence': _array({'$ref': '#/$defs/record'})}}
    return {'type': 'object', 'additionalProperties': False, 'required': ['verdicts', 'coverage_verdicts', 'witness_verdicts'], '$defs': defs,
            'properties': {'verdicts': _array({'anyOf': [approved, rejected]}, limit=len(items)) if items
                           else {'type': 'array', 'maxItems': 0},
                           **review_properties(coverage_units, witnesses)}}


def _check_proposal(proposal_request, reply):
    from packages.plugins.memory.src.tei_memory.codex_cli import _validate

    if (proposal_request.get('contract') != PROPOSAL_CONTRACT
            or proposal_request.get('prompt') != PROPOSAL_PROMPT
            or proposal_request.get('data', {}).get('contract') != PROPOSAL_REQUEST_CONTRACT
            or proposal_request.get('output_signature') != PROPOSAL_SIGNATURE):
        raise ValueError('Proposal request contract is not current')
    if request_digest(proposal_request) != proposal_request['request_sha256']:
        raise ValueError('The proposal request does not match its hash')
    _validate(reply, proposal_request['schema'], proposal_request['schema'])
    validate_grounding(proposal_request, reply)
    return {item['ref']: item for item in reply['items']}


def _part(by_ref, items):
    part = list(by_ref) if items is None else list(items)
    if (not part and by_ref) or len(set(part)) != len(part) or any(ref not in by_ref for ref in part):
        raise ValueError('A review part must name distinct items of the proposal')
    if any(target not in part for ref in part for target in _dependencies(by_ref[ref])):
        raise ValueError('A review part must contain every new node its items depend on')
    order = list(by_ref)
    return sorted(part, key=order.index)


def _render_findings(findings, by_ref, part):
    rows = []
    for finding in findings:
        keys = FINDING_KEYS.get(finding.get('code'))
        if keys is None or finding.get('item') not in by_ref or finding['item'] not in NEW_REFS:
            raise ValueError('A Tier 0 finding must name a known code and a new item of the proposal')
        if finding['item'] in part:
            rows.append({key: finding[key] for key in keys})
    return rows


def build_review_request(proposal_request, reply, findings, items=None):
    """The exact review input for one proposal, or for one part from ``review_parts``.

    ``findings`` are the ``tier0_findings`` of this reply. The window DATA is
    the proposal request's own, so both models read identical records.
    """
    by_ref = _check_proposal(proposal_request, reply)
    part = _part(by_ref, items)
    owners = coverage_owners(reply)
    coverage_units = [row['ref'] for row in proposal_request['data']['source_units']
                      if owners[row['ref']] in part or not by_ref]
    witnesses = [{'ref': f'w{number}', **row} for number, row in enumerate(reply['witnesses'], 1)
                 if row['item'] in part]
    data = {'contract': REQUEST_CONTRACT, **{key: proposal_request['data'][key] for key in WINDOW_FIELDS},
            'proposal': [_render_item(by_ref[ref]) for ref in part],
            'findings': _render_findings(findings, by_ref, part),
            'coverage_proposal': [_render_item(item) for item in reply['items']],
            'uncovered': reply['uncovered'], 'source_coverage': reply['source_coverage'],
            'coverage_units': coverage_units, 'witnesses': witnesses}
    expand_source_units(data, proposal_request['refs'])
    request = {'task': TASK, 'contract': CONTRACT, 'window': proposal_request['window'],
               'proposal_request_sha256': proposal_request['request_sha256'], 'reply_sha256': digest(reply),
               'items': part, 'prompt': PROMPT, 'output_signature': SIGNATURE, 'data': data,
               'schema': review_schema(proposal_request['refs'], reply, part, coverage_units,
                                       [row['ref'] for row in witnesses]),
               'coverage_units': coverage_units, 'witnesses': [row['ref'] for row in witnesses]}
    request['request_sha256'] = digest({key: request[key] for key in REQUEST_FIELDS})
    return request


def _check_review_request(request, proposal_request, reply, by_ref):
    if request.get('task') != TASK or request.get('contract') != CONTRACT:
        raise ValueError('Not an L1 batch review request')
    if digest({key: request[key] for key in REQUEST_FIELDS}) != request['request_sha256']:
        raise ValueError('A review request does not match its hash')
    if (request['proposal_request_sha256'] != proposal_request['request_sha256']
            or request['reply_sha256'] != digest(reply)):
        raise ValueError('A review request belongs to a different proposal')
    part = _part(by_ref, request['items'])
    data = request['data']
    expected = build_review_request(proposal_request, reply, data.get('findings', []), part)
    if (part != request['items'] or request['prompt'] != PROMPT or request['output_signature'] != SIGNATURE
            or data.get('contract') != REQUEST_CONTRACT
            or any(data.get(key) != proposal_request['data'][key] for key in WINDOW_FIELDS)
            or data.get('proposal') != [_render_item(by_ref[ref]) for ref in part]
            or request['schema'] != expected['schema']
            or any(request.get(key) != expected[key] for key in ('coverage_units', 'witnesses'))
            or any(data.get(key) != expected['data'][key] for key in
                   ('coverage_proposal', 'source_coverage', 'uncovered', 'coverage_units', 'witnesses'))):
        raise ValueError('A review request does not show the proposal it is bound to')


def _check_verdict(row, item):
    ref, new = item['ref'], item['ref'] in NEW_REFS
    if (new and item['kind'] in ABSTRACT_KINDS) == (row['generality'] == 'n/a'):
        raise ValueError(f'Verdict for {ref} uses generality {row["generality"]}, which does not fit the item')
    if len(set(row['evidence'])) != len(row['evidence']):
        raise ValueError(f'Verdict for {ref} repeats evidence')
    drop = row.get('drop', {})
    for field, targets in drop.items():
        if len(set(targets)) != len(targets) or not set(targets) <= set(item.get(field, ())):
            raise ValueError(f'Verdict for {ref} drops a link the item does not have')
    if (row['approved'] and not new
            and all(set(item.get(field, ())) <= set(drop.get(field, ())) for field in LINK_FIELDS)):
        raise ValueError(f'Verdict for {ref} drops every link of a reused node; reject it instead')


def apply_review(proposal_request, reply, reviews, document):
    """The reviewed plan: only approved items, minus dropped and dependent links.

    ``reviews`` are (review request, review reply) pairs whose parts cover
    every proposal item exactly once. ``document`` is the L1 the plan applies
    to; the proposal is recompiled against it, so links it already holds are
    skipped as in ``compile_reply``. Malformed or inconsistent verdicts raise
    ValueError (invalid output); the program never repairs or rewrites them.
    """
    from packages.plugins.memory.src.tei_memory.codex_cli import _validate
    from .maintenance import _navigation

    by_ref = _check_proposal(proposal_request, reply)
    compiled = compile_reply(proposal_request, reply, document)
    verdicts, coverage_verdicts, witness_verdicts = {}, {}, {}
    units = {row['ref']: row for row in expand_source_units(proposal_request['data'], proposal_request['refs'])}
    witness_by_ref = {row['ref']: row for row in compiled['grounding']['witnesses']}
    if not reviews:
        raise ValueError('Every proposal, including an empty one, requires independent coverage review')
    for request, answer in reviews:
        _check_review_request(request, proposal_request, reply, by_ref)
        _validate(answer, request['schema'], request['schema'])
        seen = [row['item'] for row in answer['verdicts']]
        if len(set(seen)) != len(seen) or set(seen) != set(request['items']):
            raise ValueError('Each reviewed item needs exactly one verdict')
        validate_coverage_verdicts(answer['coverage_verdicts'], request['coverage_units'], units)
        for row in answer['coverage_verdicts']:
            if row['unit'] in coverage_verdicts:
                raise ValueError('A source unit is reviewed in more than one part')
            coverage_verdicts[row['unit']] = row
        seen_witnesses = [row['witness'] for row in answer['witness_verdicts']]
        if len(seen_witnesses) != len(request['witnesses']) or set(seen_witnesses) != set(request['witnesses']):
            raise ValueError('Every assigned witness needs exactly one verdict')
        for row in answer['witness_verdicts']:
            if row['witness'] in witness_verdicts:
                raise ValueError('A witness is reviewed in more than one part')
            witness_verdicts[row['witness']] = row
        for row in answer['verdicts']:
            if row['item'] in verdicts:
                raise ValueError('An item is reviewed in more than one part')
            _check_verdict(row, by_ref[row['item']])
            verdicts[row['item']] = row
    if set(verdicts) != set(by_ref):
        raise ValueError('Every proposal item must be reviewed exactly once')
    if set(coverage_verdicts) != set(units) or set(witness_verdicts) != set(witness_by_ref):
        raise ValueError('Every source unit and witness must be reviewed exactly once')
    for ref, decision in witness_verdicts.items():
        witness = witness_by_ref[ref]
        verdict = verdicts[witness['item']]
        if not decision['approved'] and verdict['approved']:
            if (witness['field'] == 'participant'
                    or witness['target'] not in verdict.get('drop', {}).get(witness['field'], [])):
                raise ValueError('An unsupported witness requires dropping its link or rejecting its item')
    status = {ref: 'approved' if row['approved'] else 'rejected' for ref, row in verdicts.items()}
    removed = {ref for ref, value in status.items() if value == 'rejected' and ref in NEW_REFS}
    changed = True
    while changed:
        changed = False
        for ref, item in by_ref.items():
            if status[ref] == 'approved' and any(part['node'] in removed for part in item.get('participants', ())):
                status[ref] = 'excluded_by_dependency'
                removed.add(ref)
                changed = True
    refs = proposal_request['refs']
    ids = {**refs['nodes'], **{record['ref']: record['node_id'] for record in compiled['items']}}
    excluded, audit, covered = set(), [], defaultdict(list)
    for ref, item in by_ref.items():
        row, node = verdicts[ref], ids[ref]
        kept = status[ref] == 'approved'
        drop = row.get('drop', {}) if kept else {}
        record = {'ref': ref, 'node_id': node, 'new': ref in NEW_REFS, 'status': status[ref],
                  'generality': row['generality'], 'reason': row['reason'],
                  'evidence': [{'target_kind': 'episode', 'target_id': refs['episodes'][key]} if key in refs['episodes']
                               else {'target_kind': 'concept', 'target_id': refs['concepts'][key]}
                               for key in row['evidence']],
                  'dropped': [], 'excluded_by_dependency': []}
        for field, kind, table in HARDLINK_FIELDS:
            for target in item.get(field, ()):
                link_id = _uuid('hardlink', node, kind, refs[table][target])
                if not kept or target in drop.get(field, ()):
                    excluded.add(link_id)
                    if kept:
                        record['dropped'].append({'field': field, 'target': target})
                elif field == 'episodes':
                    covered[target].append(ref)
        for field, relation in LINKS.items():
            for target in item.get(field, ()):
                edge_id = _uuid('edge', node, relation, ids[target])
                if not kept or target in drop.get(field, ()) or target in removed:
                    excluded.add(edge_id)
                    if kept:
                        key = 'dropped' if target in drop.get(field, ()) else 'excluded_by_dependency'
                        record[key].append({'field': field, 'target': target})
        audit.append(record)
    add = compiled['plan']['operations'][0]
    survivors = {ids[ref] for ref, value in status.items() if value == 'approved' and ref in NEW_REFS}
    final = {**add, 'reason': f'P4 window {proposal_request["window"]}, proposal '
                              f'{proposal_request["request_sha256"][:16]}',
             'nodes': [row for row in add['nodes'] if row['id'] in survivors],
             'hardlinks': [row for row in add['hardlinks'] if row['id'] not in excluded],
             'edges': [row for row in add['edges'] if row['id'] not in excluded]}
    _navigation({'index_nodes': [*document['index_nodes'], *final['nodes']],
                 'exploration_edges': [*document['exploration_edges'], *final['edges']],
                 'hardlinks': [*document['hardlinks'], *final['hardlinks']]},
                _CombinedTargets(document, proposal_request))
    refs_by_node = {ids[ref]: ref for ref in by_ref}
    warnings = [{'code': 'abstract_dead_end', 'item': refs_by_node[node]}
                for node in dead_ends(document, final, [row['id'] for row in final['nodes']])]
    proposed = compiled['coverage']['covered']
    counts = {value: sum(1 for item in status.values() if item == value)
              for value in ('approved', 'rejected', 'excluded_by_dependency')}
    counts.update(dropped_links=sum(len(row['dropped']) for row in audit),
                  excluded_links=sum(len(row['excluded_by_dependency']) for row in audit))
    operations = [final] if final['nodes'] or final['hardlinks'] or final['edges'] else []
    graph_ids = {witness_key(row): row['graph_id'] for row in compiled['grounding']['witnesses']}
    grounding = finalize_grounding(compiled['grounding'],
                                   [coverage_verdicts[row['ref']] for row in proposal_request['data']['source_units']],
                                   [witness_verdicts[row['ref']] for row in compiled['grounding']['witnesses']],
                                   status, excluded, graph_ids)
    return {'plan': {'operations': operations, 'reason': final['reason']}, 'items': audit,
            'grounding': grounding,
            'present': compiled['present'], 'warnings': warnings, 'counts': counts,
            'coverage': {'covered': {episode: covered[episode] for episode in refs['episodes'] if covered[episode]},
                         'coverage_gap': [episode for episode in refs['episodes']
                                          if episode in proposed and not covered[episode]],
                         'uncovered': compiled['coverage']['uncovered']}}
