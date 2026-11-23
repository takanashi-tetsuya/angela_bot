"""P3 batch proposal contract: one planned window in, additive L1 abstractions out.

The model only chooses which abstractions the window's Episodes instantiate,
which existing nodes they reuse, and which supplied records and nodes they
point to. The program owns every ID, hardlink and edge record
(``compile_reply``), so no reply text becomes an L1 field it did not name.

The request is the window's L2 view from ``window_data``. Every Concept description is retained, including seeded people. A complete
field inventory binds exact quotes and link witnesses to supplied L2 hashes.
Seed nodes travel as labels because their descriptions are generated lists. The prompt carries a short output signature instead of the JSON
Schema, and the reply is validated locally against the complete,
request-specific schema.

Tier 0 findings (``tier0_findings``) are warnings for the independent review
and for metrics. They never block, rewrite or reroll a reply.
"""
from __future__ import annotations

from collections import defaultdict
import json
import re
from uuid import NAMESPACE_URL, uuid5

from .answer_growth import digest
from .l1_seed import HUB_SOURCE, PERSON_SOURCE
from .l1_grounding import (compact_source_inventory, inventory, proposal_properties,
                           validate_grounding, witness_key)
from .l1_windows import window_data
from .types import STRUCTURED_INDEX_KINDS

TASK = 'l1_batch_propose'
CONTRACT = 'l1-batch-propose-v3'
REQUEST_CONTRACT = 'sennmem-l1-propose-request-v3'
PROPOSAL_SOURCE = 'l1_batch_proposal'
LABEL_ONLY_SOURCES = frozenset({PERSON_SOURCE, HUB_SOURCE})
PLAIN_KINDS = ('action', 'person', 'thing', 'explanation_pattern')
LINKS = {'who': 'Who', 'where': 'Where', 'when': 'When', 'why': 'Why',
         'equivalent': 'equivalent', 'opposite': 'opposite'}
MAX_ITEMS = 48
NEW_REFS = tuple(f'a{number}' for number in range(1, MAX_ITEMS + 1))
REQUEST_FIELDS = ('task', 'contract', 'window', 'prompt', 'output_signature', 'data', 'schema', 'refs', 'base_sha256')

PROMPT = """\
You build the abstract navigation layer (L1) over supplied memory records (L2).
DATA.episodes are event summaries; each lists the concepts it mentions. DATA.concepts are those concepts; "nodes" names the L1 nodes a concept already belongs to. DATA.nodes are existing L1 nodes; a "title" node is a form of address shared by several people.
DATA.source_records binds each record_ref to its original ID/hash and Episode context once. Each DATA.source_units entry selects one field of that record in DATA.episodes, DATA.concepts or DATA.associations; read that complete field as the unit's value.
For each episode decide which abstractions it instantiates:
- action: what is done, without its subject or any name (e.g. 約束を破る);
- relation: a relation between participant nodes, each with a role; meta_relation: a relation between relations;
- explanation_pattern: a reusable way something is explained or reasoned;
- person or thing: an entity that has no L1 node yet; link its concepts.
Reuse an existing node whenever its definition fits, as {"ref": "nN", ...links}. Create a node only if its definition still applies to other situations once participants are replaced by roles; never paraphrase one episode.
Link each abstraction to the episodes and concepts that instantiate it. Point who/where/when/why/equivalent/opposite at nodes: names and concrete objects belong there, never in an action's label or description.
Labels and descriptions are Japanese; names keep their source spelling. Use only what DATA states.
Every episode appears in some item's "episodes" or in "uncovered" with a short reason, never both. There is no per-episode semantic cap; at most 48 items fit this batch, so explicitly defer overflow facets.
Inventory every DATA.source_units field into source_coverage: split its stated meanings into inspectable facets with exact quotes. Mark each represented with item refs, not_indexable with a justification, or deferred with a reason. Do not treat one episode link as covering its other facts. Preserve negation, modality, conditions and participant roles; an entity seed does not replace its Concept description.
Every hardlink, navigation link and structural participant needs one witness: item, field, target, role (empty except participant), episode, and exact source unit quotes. A witness must use that episode or its associated Concepts/Associations; a Concept hardlink must cite that Concept or its Association. Co-occurrence does not establish why, equivalence, opposition or a participant role. Definition correctness and instance membership are separate judgments."""

SIGNATURE = """\
{"items": Item[] (at most 48), "uncovered": {"episode": E, "reason": string}[], "source_coverage": Coverage[], "witnesses": Witness[]}
Item = New | Reuse
New = {"ref": "a1".."a48", "kind": "action"|"person"|"thing"|"explanation_pattern", "label": string, "description": string, ...Links}
    | {"ref": "a1".."a48", "kind": "relation"|"meta_relation", "label": string, "description": string, "direction": "directed"|"undirected", "participants": {"node": N, "role": string}[] (2 or more), ...Links}
Reuse = {"ref": an "nN" of DATA.nodes, ...Links}
Links, each optional and omitted when empty: "episodes": E[], "concepts": C[], "who": N[], "where": N[], "when": N[], "why": N[], "equivalent": N[], "opposite": N[]
Coverage = {"unit": U, "facets": {"ref": unique string, "quote": exact substring, "description": string, "status": "represented"|"not_indexable"|"deferred", "items": I[], "reason": string}[] (nonempty)}, exactly one per source unit. Only represented facets name items.
Witness = {"item": I, "field": "episodes"|"concepts"|"who"|"where"|"when"|"why"|"equivalent"|"opposite"|"participant", "target": E|C|N, "role": string, "episode": E, "locators": {"unit": U, "quote": nonempty exact substring}[] (nonempty)}
E = "eN" of DATA.episodes; C = "cN" of DATA.concepts; N = "nN" of DATA.nodes or an "aN" defined in this reply; I = a reply item ref; U = a DATA.source_units ref"""


def _uuid(*parts):
    return str(uuid5(NAMESPACE_URL, json.dumps([CONTRACT, *parts], ensure_ascii=False)))


def _structure(node):
    from .maintenance import _node
    return _node(node).structure


def _window_links(records, window):
    """Each Episode's Associations inside this window, in release order."""
    selected = set(window['associations'])
    return {identifier: [key for key in records.links[identifier] if key in selected]
            for identifier in window['episodes']}


def _hardlinks_by_target(document):
    result = defaultdict(list)
    for link in document['hardlinks']:
        result[(link['target_kind'], link['target_id'])].append(link['abstract_id'])
    return result


def _render_node(node, ref, refs):
    if node['source'] in LABEL_ONLY_SOURCES:
        row = {'ref': ref, 'kind': node['kind'], 'label': node['label']}
        if node['source'] == HUB_SOURCE:
            row['title'] = True
        return row
    row = {'ref': ref, 'kind': node['kind'], 'label': node['label']}
    structure = _structure(node)
    if structure is None:
        if node['description']:
            row['description'] = node['description']
        return row
    if structure['description']:
        row['description'] = structure['description']
    row['direction'] = structure['direction']
    row['participants'] = [{'node': refs[item['node_id']], 'role': item['role']}
                           for item in structure['participants']]
    return row


def build_request(records, window, document, candidate_ids=(), *, base_sha256=None):
    """The exact model input for one planned window, with its wire references.

    ``document`` is the L1 navigation document the window is proposed
    against. ``candidate_ids`` are reuse candidates in order (exact hits
    first, then quota picks). Nodes hardlinked to the window's records are
    always supplied, and structured nodes bring their participants, so every
    reference in DATA resolves inside DATA. A wave shares one base, so its
    ``base_sha256`` may be passed instead of hashing the document per window.
    """
    nodes = {node['id']: node for node in document['index_nodes']}
    links = _window_links(records, window)
    data, concepts = window_data(records, window['episodes'], links)
    linked = _hardlinks_by_target(document)
    order = list(dict.fromkeys(candidate_ids))
    if any(identifier not in nodes for identifier in order):
        raise ValueError('A reuse candidate is not a node of the L1 document')
    for kind, identifiers in (('concept', concepts), ('episode', window['episodes'])):
        for identifier in identifiers:
            order.extend(key for key in linked[(kind, identifier)] if key not in order)
    position = 0
    while position < len(order):
        structure = _structure(nodes[order[position]])
        if structure is not None:
            order.extend(item['node_id'] for item in structure['participants'] if item['node_id'] not in order)
        position += 1
    node_refs = {identifier: f'n{number}' for number, identifier in enumerate(order, 1)}
    rendered_concepts = []
    for row, identifier in zip(data['concepts'], concepts):
        owners = [key for key in order if key in linked[('concept', identifier)]]
        if owners:
            row = {**row, 'nodes': [node_refs[key] for key in owners]}
        rendered_concepts.append(row)
    wire = {'contract': REQUEST_CONTRACT, 'association_default': data['association_default'],
            'episodes': data['episodes'], 'concepts': rendered_concepts,
            'nodes': [_render_node(nodes[key], node_refs[key], node_refs) for key in order]}
    refs = {'episodes': {row['ref']: key for row, key in zip(data['episodes'], window['episodes'])},
            'concepts': {row['ref']: key for row, key in zip(data['concepts'], concepts)},
            'nodes': {ref: key for key, ref in node_refs.items()}}
    wire['associations'], units = inventory(records, window, refs)
    compact_source_inventory(wire, units, refs)
    schema = reply_schema(refs, units)
    request = {'task': TASK, 'contract': CONTRACT, 'window': window['id'], 'prompt': PROMPT,
               'output_signature': SIGNATURE, 'data': wire, 'schema': schema, 'refs': refs,
               'base_sha256': base_sha256 or digest(document)}
    request['request_sha256'] = request_digest(request)
    return request


def request_digest(request):
    """The hash a proposal request is bound by; a stored request must still match it."""
    return digest({key: request[key] for key in REQUEST_FIELDS})


def _array(items, *, limit=None):
    value = {'type': 'array', 'items': items}
    if limit is not None:
        value['maxItems'] = limit
    return value


def reply_schema(refs, source_units):
    """Enumerated wire refs; each node may link any number of supplied L2 refs.

    MAX_ITEMS bounds proposal items in one call, not a node's hardlink count.
    """
    defs = {'episode': {'enum': list(refs['episodes'])}, 'node': {'enum': [*refs['nodes'], *NEW_REFS]},
            'text': {'type': 'string', 'minLength': 1}}
    if refs['concepts']:
        defs['concept'] = {'enum': list(refs['concepts'])}
    links = {'episodes': _array({'$ref': '#/$defs/episode'}),
             'concepts': _array({'$ref': '#/$defs/concept'}) if refs['concepts']
             else {'type': 'array', 'maxItems': 0},
             **{field: _array({'$ref': '#/$defs/node'}) for field in LINKS}}
    defined = {'ref': {'enum': list(NEW_REFS)}, 'label': {'$ref': '#/$defs/text'}, 'description': {'type': 'string'}}
    plain = {'type': 'object', 'additionalProperties': False,
             'required': ['ref', 'kind', 'label', 'description'],
             'properties': {**defined, 'kind': {'enum': list(PLAIN_KINDS)}, **links}}
    structured = {'type': 'object', 'additionalProperties': False,
                  'required': ['ref', 'kind', 'label', 'description', 'direction', 'participants'],
                  'properties': {**defined, 'kind': {'enum': list(STRUCTURED_INDEX_KINDS)},
                                 'direction': {'enum': ['directed', 'undirected']},
                                 'participants': {'type': 'array', 'minItems': 2, 'items': {
                                     'type': 'object', 'additionalProperties': False, 'required': ['node', 'role'],
                                     'properties': {'node': {'$ref': '#/$defs/node'},
                                                    'role': {'$ref': '#/$defs/text'}}}},
                                 **links}}
    choices = [plain, structured]
    if refs['nodes']:
        choices.append({'type': 'object', 'additionalProperties': False, 'required': ['ref'],
                        'properties': {'ref': {'enum': list(refs['nodes'])}, **links}})
    return {'type': 'object', 'additionalProperties': False, 'required': ['items', 'uncovered', 'source_coverage', 'witnesses'], '$defs': defs,
            'properties': {**proposal_properties(refs, source_units, NEW_REFS),
                           'items': _array({'anyOf': choices}, limit=MAX_ITEMS),
                           'uncovered': _array({'type': 'object', 'additionalProperties': False,
                                                'required': ['episode', 'reason'],
                                                'properties': {'episode': {'$ref': '#/$defs/episode'},
                                                               'reason': {'$ref': '#/$defs/text'}}})}}


class _Targets:
    """The second-layer lookups navigation validation needs, limited to this window."""

    def __init__(self, request):
        self.concepts = set(request['refs']['concepts'].values())
        self.episodes = set(request['refs']['episodes'].values())

    def get_concept(self, identifier):
        if identifier not in self.concepts:
            raise KeyError(identifier)

    def get_episode(self, identifier):
        if identifier not in self.episodes:
            raise KeyError(identifier)


def _unique(values, field, ref):
    if len(set(values)) != len(values):
        raise ValueError(f'Item {ref} repeats a reference in {field}')
    return values


def compile_reply(request, reply, document):
    """Program-owned L1 records for one reply, as a single additive plan.

    ``document`` is the L1 the plan applies to; it may have grown since the
    request was built, so links it already holds are skipped, not repeated.
    Structural, reference and coverage errors raise ValueError: they make
    the reply invalid output. Semantic quality is left to the review.
    """
    from packages.plugins.memory.src.tei_memory.codex_cli import _validate
    from .maintenance import _navigation

    if (request.get('contract') != CONTRACT or request.get('prompt') != PROMPT
            or request.get('data', {}).get('contract') != REQUEST_CONTRACT
            or request.get('output_signature') != SIGNATURE
            or request_digest(request) != request.get('request_sha256')):
        raise ValueError('Proposal request contract or hash is not current')
    _validate(reply, request['schema'], request['schema'])
    refs = request['refs']
    items = reply['items']
    names = [item['ref'] for item in items]
    if len(set(names)) != len(names):
        raise ValueError('A reply item reference is used twice')
    node_ids = {ref: _uuid('node', request['request_sha256'], ref) for ref in names if ref in NEW_REFS}
    node_ids.update({ref: key for ref, key in refs['nodes'].items()})

    def resolve(ref, owner):
        if ref in NEW_REFS and ref not in names:
            raise ValueError(f'Item {owner} points at {ref}, which this reply does not define')
        return node_ids[ref]
    hardlinks = {(link['abstract_id'], link['target_kind'], link['target_id']): link['id']
                 for link in document['hardlinks']}
    edges = {(edge['source_id'], edge['relation'], edge['target_id']): edge['id']
             for edge in document['exploration_edges']}
    nodes, new_links, new_edges, compiled = [], [], [], []
    present = {'hardlinks': 0, 'edges': 0}
    covered = defaultdict(list)
    for item in items:
        ref, new = item['ref'], item['ref'] in NEW_REFS
        node_id = node_ids[ref]
        if new:
            row = {'id': node_id, 'label': item['label'], 'kind': item['kind'], 'description': item['description'],
                   'scope': '', 'source': PROPOSAL_SOURCE}
            if item['kind'] in STRUCTURED_INDEX_KINDS:
                row.update(direction=item['direction'], participants=[
                    {'node_id': resolve(part['node'], ref), 'role': part['role']} for part in item['participants']])
            nodes.append(row)
        record = {'ref': ref, 'node_id': node_id, 'new': new, 'hardlinks': [], 'edges': [],
                  'depends_on': sorted({part['node'] for part in item.get('participants', ())
                                        if part['node'] in NEW_REFS} - {ref})}
        for field, kind, table in (('episodes', 'episode', 'episodes'), ('concepts', 'concept', 'concepts')):
            for target in _unique(item.get(field, []), field, ref):
                key = (node_id, kind, refs[table][target])
                if field == 'episodes':
                    covered[target].append(ref)
                if key in hardlinks:
                    present['hardlinks'] += 1
                    continue
                hardlinks[key] = _uuid('hardlink', *key)
                link = {'id': _uuid('hardlink', *key), 'abstract_id': node_id, 'target_kind': kind,
                        'target_id': key[2]}
                new_links.append(link)
                record['hardlinks'].append(link['id'])
        for field, relation in LINKS.items():
            for target in _unique(item.get(field, []), field, ref):
                if target == ref:
                    raise ValueError(f'Item {ref} points {field} at itself')
                if target in NEW_REFS:
                    record['depends_on'] = sorted({*record['depends_on'], target})
                key = (node_id, relation, resolve(target, ref))
                if key in edges:
                    present['edges'] += 1
                    continue
                edges[key] = _uuid('edge', *key)
                edge = {'id': _uuid('edge', *key), 'source_id': node_id, 'target_id': key[2], 'relation': relation,
                        'weight': 1.0, 'confidence': 1.0, 'source': PROPOSAL_SOURCE, 'status': 'inferred'}
                new_edges.append(edge)
                record['edges'].append(edge['id'])
        if not new and not any(item.get(field) for field in ('episodes', 'concepts', *LINKS)):
            raise ValueError(f'Reused node {ref} must add at least one link')
        compiled.append(record)
    uncovered = [row['episode'] for row in reply['uncovered']]
    if len(set(uncovered)) != len(uncovered):
        raise ValueError('An Episode is listed as uncovered twice')
    for episode in refs['episodes']:
        if (episode in covered) == (episode in uncovered):
            raise ValueError(f'Episode {episode} must be covered by an item or listed as uncovered, not both')
    merged = {'index_nodes': [*document['index_nodes'], *nodes],
              'exploration_edges': [*document['exploration_edges'], *new_edges],
              'hardlinks': [*document['hardlinks'], *new_links]}
    _navigation(merged, _CombinedTargets(document, request))
    reason = f'P3 window {request["window"]}, request {request["request_sha256"][:16]}'
    plan = {'operations': [{'operation': 'add', 'reason': reason, 'source_ids': [], 'nodes': nodes,
                            'remove_edge_ids': [], 'edges': new_edges, 'remove_hardlink_ids': [],
                            'hardlinks': new_links}], 'reason': reason}
    grounding = validate_grounding(request, reply)
    created_links = {row['id'] for row in new_links}
    created_edges = {row['id'] for row in new_edges}
    for witness in grounding['witnesses']:
        witness['node_id'] = node_ids[witness['item']]
        if witness['field'] in ('episodes', 'concepts'):
            kind = 'episode' if witness['field'] == 'episodes' else 'concept'
            witness['target_kind'] = kind
            witness['target_id'] = refs[witness['field']][witness['target']]
            witness['graph_id'] = _uuid('hardlink', witness['node_id'], kind, witness['target_id'])
            existing = hardlinks[(witness['node_id'], kind, witness['target_id'])]
            if existing in created_links:
                existing = None
        elif witness['field'] == 'participant':
            witness['target_id'] = node_ids[witness['target']]
            witness['graph_id'] = witness['node_id']
            existing = None
        else:
            witness['target_id'] = node_ids[witness['target']]
            witness['relation'] = LINKS[witness['field']]
            witness['graph_id'] = _uuid('edge', witness['node_id'], witness['relation'], witness['target_id'])
            existing = edges[(witness['node_id'], witness['relation'], witness['target_id'])]
            if existing in created_edges:
                existing = None
        witness['existing_graph_id'] = existing
    return {'plan': plan, 'items': compiled, 'present': present, 'grounding': grounding,
            'coverage': {'covered': {episode: covered[episode] for episode in refs['episodes'] if covered[episode]},
                         'uncovered': {row['episode']: row['reason'] for row in reply['uncovered']}}}


class _CombinedTargets(_Targets):
    """Existing hardlink targets stay valid; new ones must belong to this window."""

    def __init__(self, document, request):
        super().__init__(request)
        for link in document['hardlinks']:
            (self.concepts if link['target_kind'] == 'concept' else self.episodes).add(link['target_id'])


_KANA = re.compile(r'[぀-ゟ゠-ヿｦ-ﾟ]')
_HAN = re.compile(r'[㐀-䶿一-鿿豈-﫿]')
_SCRIPT = (('katakana', re.compile(r'[゠-ヿｦ-ﾟ]')), ('hiragana', re.compile(r'[぀-ゟ]')),
           ('han', _HAN), ('hangul', re.compile(r'[ᄀ-ᇿ㄰-㆏가-힯]')),
           ('latin', re.compile(r'[A-Za-zＡ-Ｚａ-ｚ]')))
LABEL_FOREIGN_LIMIT = 0.5
DESCRIPTION_FOREIGN_LIMIT = 0.3
KANA_FREE_LETTERS = 12


def _script(character):
    for name, pattern in _SCRIPT:
        if pattern.match(character):
            return name
    return None


def _letters(text):
    return [character for character in text if character.isalpha()]


def _foreign(text):
    """Share of letters that are neither kana nor kanji."""
    letters = _letters(text)
    if not letters:
        return 0.
    return sum(1 for character in letters if not (_KANA.match(character) or _HAN.match(character))) / len(letters)


class NameMatcher:
    """Seed person names, matched only where the name is not part of a longer same-script word.

    "アル" in "アルバイト" is not a match, because the next character is also
    katakana; "アルが" is. Names shorter than two characters are ignored.
    """

    def __init__(self, names):
        owners = defaultdict(set)
        for node_id, values in names.items():
            for value in values:
                if isinstance(value, str) and len(value.strip()) >= 2:
                    owners[value.strip()].add(node_id)
        self.owners = dict(owners)
        self.by_first = defaultdict(list)
        for name in sorted(self.owners, key=lambda value: (-len(value), value)):
            self.by_first[name[0]].append(name)

    def find(self, text):
        found, position = [], 0
        while position < len(text):
            step = 1
            for name in self.by_first.get(text[position], ()):
                end = position + len(name)
                if not text.startswith(name, position):
                    continue
                before = _script(text[position - 1]) if position else None
                after = _script(text[end]) if end < len(text) else None
                if before != _script(name[0]) and after != _script(name[-1]):
                    found.append(name)
                    step = len(name)
                    break
            position += step
        return list(dict.fromkeys(found))


def _texts(item):
    texts = [('label', item['label']), ('description', item['description'])]
    texts.extend((f'participants[{number}].role', part['role'])
                 for number, part in enumerate(item.get('participants', ())))
    return texts


def tier0_findings(request, reply, compiled, document, matcher):
    """Warnings for the review and metrics: language, names in abstractions, dead ends.

    ``document`` is the L1 the compiled plan applies to, ``matcher`` a
    ``NameMatcher`` over seed person names. Nothing is rejected or changed.
    """
    findings = []
    for item in reply['items']:
        if item['ref'] not in NEW_REFS:
            continue
        entity = item['kind'] in ('person', 'thing')
        for field, text in _texts(item):
            if field == 'label' and entity:
                continue
            ratio = _foreign(text)
            kana_free = len(_letters(text)) >= KANA_FREE_LETTERS and not _KANA.search(text)
            limit = LABEL_FOREIGN_LIMIT if field == 'label' else DESCRIPTION_FOREIGN_LIMIT
            if ratio > limit or (field != 'label' and kana_free):
                findings.append({'code': 'language_violation', 'item': item['ref'], 'field': field,
                                 'foreign_ratio': round(ratio, 3), 'kana_free': kana_free})
        if not entity:
            for field, text in _texts(item):
                for name in matcher.find(text):
                    findings.append({'code': 'proper_noun_in_abstraction', 'item': item['ref'], 'field': field,
                                     'name': name, 'nodes': sorted(matcher.owners[name])})
    new = {record['node_id']: record['ref'] for record in compiled['items'] if record['new']}
    findings.extend({'code': 'abstract_dead_end', 'item': new[node]}
                    for node in dead_ends(document, compiled['plan']['operations'][0], new))
    return findings


def dead_ends(document, add, node_ids):
    """Those of ``node_ids`` with no hardlink and no hardlinked node within 2 undirected hops.

    Hops follow exploration edges and structural participants of ``document``
    with the ``add`` operation applied.
    """
    rows = [*document['index_nodes'], *add['nodes']]
    linked = {link['abstract_id'] for link in [*document['hardlinks'], *add['hardlinks']]}
    neighbours = defaultdict(set)
    for edge in [*document['exploration_edges'], *add['edges']]:
        neighbours[edge['source_id']].add(edge['target_id'])
        neighbours[edge['target_id']].add(edge['source_id'])
    for row in rows:
        structure = _structure(row)
        for part in structure['participants'] if structure else ():
            neighbours[row['id']].add(part['node_id'])
            neighbours[part['node_id']].add(row['id'])
    result = []
    for node_id in node_ids:
        if node_id in linked:
            continue
        frontier, seen = {node_id}, {node_id}
        for _ in range(2):
            frontier = {key for node in frontier for key in neighbours[node]} - seen
            seen |= frontier
        if not seen & linked:
            result.append(node_id)
    return result


def request_tokens(request, tokenizer):
    """Visible caller message tokens, counted on the exact Antigravity rendering."""
    from packages.plugins.memory.src.tei_memory.antigravity_cli import render_prompt

    return tokenizer.count(render_prompt(request['prompt'], request['data'], request['schema'],
                                         output_signature=request['output_signature'])) + tokenizer.framing_tokens


def candidate_ids(result):
    """Ordered node IDs from ``ReuseIndex.candidates``: exact hits, then each category's picks."""
    return [row['node_id'] for row in result['exact']] + [
        row['node_id'] for picks in result['candidates'].values() for row in picks]
