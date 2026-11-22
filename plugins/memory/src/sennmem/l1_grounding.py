"""Source-bound L1 construction sidecars; never add facts to the native graph.

These checks prove locator/reference consistency, not semantic entailment. A
separate model review examines every source unit and every proposed link.
"""
from __future__ import annotations

from copy import deepcopy
import math
import re

from .answer_growth import digest

CONTRACT = 'sennmem-l1-grounding-v2'
LINK_FIELDS = ('episodes', 'concepts', 'who', 'where', 'when', 'why', 'equivalent', 'opposite')
SOURCE_FIELDS = {'episode': ('summary',), 'concept': ('name', 'description'),
                 'association': ('relation', 'status', 'weight', 'confidence')}
COMPACT_DATA_CONTRACTS = frozenset({'sennmem-l1-propose-request-v3', 'sennmem-l1-review-request-v3'})


def inventory(records, window, refs):
    """Every supplied semantic field, with original record hash and local context."""
    episodes = {identifier: ref for ref, identifier in refs['episodes'].items()}
    concepts = {identifier: ref for ref, identifier in refs['concepts'].items()}
    associations, units = [], []
    concept_episodes = {identifier: [] for identifier in concepts}
    for number, identifier in enumerate(window['associations'], 1):
        row = records.rows['associations'][identifier]
        episode, concept = episodes[row['episode_id']], concepts[row['concept_id']]
        if episode not in concept_episodes[row['concept_id']]:
            concept_episodes[row['concept_id']].append(episode)
        associations.append({'ref': f's{number}', 'record_id': identifier,
                             'record_sha256': records.hashes['associations'][identifier],
                             'episode': episode, 'concept': concept,
                             **{field: row[field] for field in ('relation', 'status', 'weight', 'confidence')}})

    def add(table, identifier, record_ref, fields, context, concept=None):
        row = records.rows[table][identifier]
        if digest(row) != records.hashes[table][identifier]:
            raise ValueError('Source record does not match its release hash')
        for field in fields:
            value = row[field]
            unit = {'ref': f'u{len(units) + 1}', 'record_kind': table[:-1], 'record_id': identifier,
                    'record_sha256': records.hashes[table][identifier], 'record_ref': record_ref,
                    'field': field, 'value': value if isinstance(value, str) else str(value),
                    'episode_refs': context}
            if concept is not None:
                unit['concept_ref'] = concept
            units.append(unit)
    for identifier, ref in episodes.items():
        add('episodes', identifier, ref, ('summary',), [ref])
    for identifier, ref in concepts.items():
        add('concepts', identifier, ref, ('name', 'description'), concept_episodes[identifier], ref)
    for association in associations:
        add('associations', association['record_id'], association['ref'],
            ('relation', 'status', 'weight', 'confidence'), [association['episode']], association['concept'])
    return associations, units


def compact_source_inventory(data, units, refs):
    """Store provenance once per record; semantic fields stay in their typed tables.

    This is a lossless wire projection. Grounding sidecars continue to contain
    the expanded v2 units so existing quality/finalization readers need no
    schema migration. The digest binds the projection to that exact inventory.
    """
    registry = {}
    for unit in units:
        metadata = {key: deepcopy(value) for key, value in unit.items()
                    if key not in ('ref', 'field', 'value')}
        previous = registry.setdefault(unit['record_ref'], metadata)
        if previous != metadata:
            raise ValueError('Source fields disagree about their record provenance')
    data['source_records'] = list(registry.values())
    data['source_units'] = [{key: unit[key] for key in ('ref', 'record_ref', 'field')} for unit in units]
    data['source_inventory_sha256'] = digest(units)
    data['associations'] = [{key: value for key, value in row.items()
                             if key not in ('record_id', 'record_sha256')} for row in data['associations']]
    if expand_source_units(data, refs) != units:
        raise ValueError('Compact source inventory does not round-trip exactly')


def expand_source_units(data, refs=None):
    """Validate and reconstruct complete locator rows from current compact DATA.

    Historical v2 DATA with full units remains readable; it is never silently
    accepted as v3. This checks internal binding and exact field preservation,
    not semantic truth or a fresh verification of the original L2 database.
    """
    if data.get('contract') not in COMPACT_DATA_CONTRACTS:
        if 'source_records' in data or any('value' not in unit for unit in data['source_units']):
            raise ValueError('Compact source inventory requires a v3 DATA contract')
        return deepcopy(data['source_units'])
    if not isinstance(data.get('source_records'), list) or not isinstance(data.get('source_units'), list):
        raise ValueError('Compact source inventory requires records and units')
    from .l1_windows import ASSOCIATION_DEFAULT

    if data.get('association_default') != ASSOCIATION_DEFAULT:
        raise ValueError('Source Association defaults do not match their contract')
    typed = {}
    for kind in SOURCE_FIELDS:
        rows = data.get(kind + 's')
        if not isinstance(rows, list):
            raise ValueError('Source semantic tables must be complete arrays')
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError('Source semantic records must be objects')
            ref = row.get('ref')
            if not isinstance(ref, str) or not ref or ref in typed:
                raise ValueError('Source record references must be unique')
            if any(field not in row for field in SOURCE_FIELDS[kind]):
                raise ValueError('A source semantic record is missing a required field')
            for field in SOURCE_FIELDS[kind]:
                value = row[field]
                if field in ('weight', 'confidence'):
                    valid = type(value) in (int, float) and math.isfinite(value)
                else:
                    valid = isinstance(value, str)
                if not valid:
                    raise ValueError('A source semantic field has an invalid type')
            typed[ref] = (kind, row)
    episodes = {ref for ref, (kind, _) in typed.items() if kind == 'episode'}
    concepts = {ref for ref, (kind, _) in typed.items() if kind == 'concept'}
    concept_episodes = {ref: [] for ref in concepts}
    episode_concepts = {ref: [] for ref in episodes}
    for kind, row in typed.values():
        if kind == 'association':
            if row.get('episode') not in episodes or row.get('concept') not in concepts:
                raise ValueError('An Association must bind supplied Episode and Concept records')
            contexts = concept_episodes[row['concept']]
            if row['episode'] not in contexts:
                contexts.append(row['episode'])
            extras = {field: row[field] for field, default in ASSOCIATION_DEFAULT.items()
                      if row[field] != default}
            episode_concepts[row['episode']].append({'ref': row['concept'], **extras} if extras else row['concept'])
    if any(typed[ref][1].get('concepts') != links for ref, links in episode_concepts.items()):
        raise ValueError('Episode Concept links do not match the complete Association closure')
    registry, identifiers = {}, set()
    for record in data['source_records']:
        if not isinstance(record, dict):
            raise ValueError('Source registry records must be objects')
        ref, kind = record.get('record_ref'), record.get('record_kind')
        required = {'record_ref', 'record_kind', 'record_id', 'record_sha256', 'episode_refs'}
        if kind in ('concept', 'association'):
            required.add('concept_ref')
        if (set(record) != required or not isinstance(ref, str)
                or ref not in typed or typed[ref][0] != kind or ref in registry):
            raise ValueError('Source registry must bind each typed record exactly once')
        identifier = record['record_id']
        sha = record['record_sha256']
        if (not isinstance(identifier, str) or not identifier or (kind, identifier) in identifiers
                or not isinstance(sha, str) or re.fullmatch('[0-9a-f]{64}', sha) is None):
            raise ValueError('Source registry record ID/hash must be valid and unique')
        identifiers.add((kind, identifier))
        if refs is not None and kind in ('episode', 'concept') and refs[kind + 's'].get(ref) != identifier:
            raise ValueError('Source registry ID does not match its bound request reference')
        row = typed[ref][1]
        contexts = ([ref] if kind == 'episode' else concept_episodes[ref] if kind == 'concept'
                    else [row['episode']])
        concept = ref if kind == 'concept' else row.get('concept')
        if record['episode_refs'] != contexts or (kind != 'episode' and record['concept_ref'] != concept):
            raise ValueError('Source registry context does not match its Association closure')
        registry[ref] = record
    if set(registry) != set(typed):
        raise ValueError('Source registry does not cover every semantic record')
    if refs is not None and (set(refs['episodes']) != episodes or set(refs['concepts']) != concepts):
        raise ValueError('Source semantic records do not match their bound request references')
    result, names, fields = [], set(), set()
    for unit in data['source_units']:
        if not isinstance(unit, dict):
            raise ValueError('Source units must be objects')
        ref, record_ref, field = unit.get('ref'), unit.get('record_ref'), unit.get('field')
        if (set(unit) != {'ref', 'record_ref', 'field'} or not isinstance(ref, str) or not ref
                or ref in names or not isinstance(record_ref, str) or record_ref not in registry
                or field not in SOURCE_FIELDS[registry[record_ref]['record_kind']]
                or (record_ref, field) in fields):
            raise ValueError('Source units must reference distinct complete record fields')
        names.add(ref)
        fields.add((record_ref, field))
        result.append({'ref': ref, **deepcopy(registry[record_ref]), 'field': field,
                       'value': str(typed[record_ref][1][field])})
    if fields != {(ref, field) for ref, (kind, _) in typed.items() for field in SOURCE_FIELDS[kind]}:
        raise ValueError('Source units must cover every semantic field exactly once')
    if digest(result) != data.get('source_inventory_sha256'):
        raise ValueError('Compact source inventory does not match its bound hash')
    return result


def _object(properties, required=None):
    return {'type': 'object', 'additionalProperties': False,
            'required': list(properties) if required is None else required, 'properties': properties}


def _array(items, minimum=0):
    return {'type': 'array', 'items': items, 'minItems': minimum}


def proposal_properties(refs, source_units, new_refs):
    units = {'enum': [row['ref'] for row in source_units]}
    item = {'enum': [*refs['nodes'], *new_refs]}
    text = {'type': 'string', 'minLength': 1}
    locator = _object({'unit': units, 'quote': {'type': 'string'}})
    facet = _object({'ref': text, 'quote': {'type': 'string'}, 'description': text,
                     'status': {'enum': ['represented', 'not_indexable', 'deferred']},
                     'items': _array(item), 'reason': text})
    target = {'enum': [*refs['episodes'], *refs['concepts'], *refs['nodes'], *new_refs]}
    witness = _object({'item': item, 'field': {'enum': [*LINK_FIELDS, 'participant']},
                       'target': target, 'role': {'type': 'string'},
                       'episode': {'enum': list(refs['episodes'])}, 'locators': _array(locator, 1)})
    return {'source_coverage': _array(_object({'unit': units, 'facets': _array(facet, 1)})),
            'witnesses': _array(witness)}


def link_keys(reply):
    for item in reply['items']:
        for field in LINK_FIELDS:
            for target in item.get(field, ()):
                yield item['ref'], field, target, ''
        for participant in item.get('participants', ()):
            yield item['ref'], 'participant', participant['node'], participant['role']


def witness_key(witness):
    return tuple(witness[key] for key in ('item', 'field', 'target', 'role'))


def validate_grounding(request, reply):
    """Exhaustive unit accounting and one local exact-source witness per link."""
    expanded = expand_source_units(request['data'], request.get('refs'))
    units = {row['ref']: row for row in expanded}
    items = {row['ref']: row for row in reply['items']}
    rows = reply['source_coverage']
    if len(rows) != len(units) or {row['unit'] for row in rows} != set(units):
        raise ValueError('Every source unit needs exactly one coverage row')
    seen_facets = set()
    for row in rows:
        source = units[row['unit']]
        for facet in row['facets']:
            if facet['ref'] in seen_facets:
                raise ValueError('A source facet reference is used twice')
            seen_facets.add(facet['ref'])
            if not source['value'].strip() and (facet['status'] != 'not_indexable'
                                                or facet['quote'] != source['value']):
                raise ValueError('An empty or whitespace-only source field must be explicitly not_indexable')
            if facet['quote'] not in source['value'] or (source['value'] and not facet['quote']):
                raise ValueError('A facet quote must occur in its exact source field')
            if len(set(facet['items'])) != len(facet['items']) or any(ref not in items for ref in facet['items']):
                raise ValueError('A facet must name distinct defined proposal items')
            if (facet['status'] == 'represented') != bool(facet['items']):
                raise ValueError('Only a represented facet names one or more proposal items')
    expected = list(link_keys(reply))
    if len(expected) != len(set(expected)):
        raise ValueError('A link or structural participant is repeated')
    found = []
    for witness in reply['witnesses']:
        key = witness_key(witness)
        found.append(key)
        if key not in expected:
            raise ValueError('A witness must name an exact proposed link or participant')
        if witness['field'] == 'episodes' and witness['episode'] != witness['target']:
            raise ValueError('An Episode hardlink witness must bind that same Episode')
        locator_keys = []
        for locator in witness['locators']:
            source = units[locator['unit']]
            locator_keys.append((locator['unit'], locator['quote']))
            if witness['episode'] not in source['episode_refs']:
                raise ValueError('A witness source must belong to its bound Episode or an associated Concept')
            if not locator['quote'].strip() or locator['quote'] not in source['value']:
                raise ValueError('A witness quote must occur in its exact nonempty source field')
        if len(set(locator_keys)) != len(locator_keys):
            raise ValueError('A witness repeats a source locator')
        if witness['field'] == 'concepts' and not any(
                units[locator['unit']].get('concept_ref') == witness['target'] for locator in witness['locators']):
            raise ValueError('A Concept hardlink witness must include that same Concept or its Association')
    if len(found) != len(expected) or set(found) != set(expected):
        raise ValueError('Every proposed link and structural participant needs exactly one witness')
    return {'contract': CONTRACT, 'semantic_status': 'unreviewed_not_gold',
            'source_units': expanded,
            'source_coverage': deepcopy(rows),
            'witnesses': [{'ref': f'w{number}', **deepcopy(row)}
                          for number, row in enumerate(reply['witnesses'], 1)],
            'reviewed_coverage': [], 'coverage_gaps': []}


def coverage_owners(reply):
    """Each unit's single reviewer owns its first represented item, or the first item."""
    order = [row['ref'] for row in reply['items']]
    result = {}
    for row in reply['source_coverage']:
        mentioned = {ref for facet in row['facets'] for ref in facet['items']}
        result[row['unit']] = next((ref for ref in order if ref in mentioned), order[0] if order else None)
    return result


def review_properties(unit_refs, witness_refs):
    text = {'type': 'string', 'minLength': 1}
    unit_row = _object({'unit': {'enum': unit_refs}, 'approved': {'type': 'boolean'},
                        'missing_facets': _array(_object({'quote': text, 'description': text})), 'reason': text})
    witness_row = _object({'witness': {'enum': witness_refs}, 'approved': {'type': 'boolean'}, 'reason': text})
    return {'coverage_verdicts': _array(unit_row) if unit_refs else {'type': 'array', 'maxItems': 0},
            'witness_verdicts': _array(witness_row) if witness_refs else {'type': 'array', 'maxItems': 0}}


def validate_coverage_verdicts(rows, expected, units):
    if len(rows) != len(expected) or {row['unit'] for row in rows} != set(expected):
        raise ValueError('Every assigned source unit needs exactly one coverage verdict')
    for row in rows:
        if row['approved'] and row['missing_facets']:
            raise ValueError('Approved source coverage cannot contain missing facets')
        for facet in row['missing_facets']:
            if not facet['quote'].strip() or facet['quote'] not in units[row['unit']]['value']:
                raise ValueError('A missing facet quote must occur in its exact source field')


def finalize_grounding(grounding, coverage_verdicts, witness_verdicts, status, excluded, graph_ids):
    result = deepcopy(grounding)
    result['semantic_status'] = 'model_reviewed_not_gold'
    result['reviewed_coverage'] = deepcopy(coverage_verdicts)
    result['witness_verdicts'] = deepcopy(witness_verdicts)
    witness_decisions = {row['witness']: row for row in witness_verdicts}
    surviving_items_by_unit = {}
    units = {row['ref']: row for row in result['source_units']}
    for witness in result['witnesses']:
        key = witness_key(witness)
        witness['graph_id'] = graph_ids[key]
        witness['retained'] = (status[witness['item']] == 'approved'
                               and graph_ids[key] not in excluded
                               and witness_decisions[witness['ref']]['approved'])
        if witness['retained'] and witness['field'] in ('episodes', 'concepts'):
            for locator in witness['locators']:
                unit = units[locator['unit']]
                if witness['field'] == 'concepts' and unit.get('concept_ref') != witness['target']:
                    continue
                surviving_items_by_unit.setdefault(locator['unit'], []).append((witness['item'], locator['quote']))
    gaps = []
    decisions = {row['unit']: row for row in coverage_verdicts}
    for row in result['source_coverage']:
        decision = decisions[row['unit']]
        if not decision['approved']:
            gaps.append({'unit': row['unit'], 'code': 'coverage_review_rejected',
                         'reason': decision['reason'], 'missing_facets': decision['missing_facets']})
        for facet in row['facets']:
            facet['retained_items'] = [ref for ref in facet['items']
                                      if any(owner == ref and facet['quote'] in quote for owner, quote
                                             in surviving_items_by_unit.get(row['unit'], []))]
            if facet['status'] == 'deferred':
                gaps.append({'unit': row['unit'], 'facet': facet['ref'], 'code': 'deferred', 'reason': facet['reason']})
            elif facet['status'] == 'represented' and not facet['retained_items']:
                gaps.append({'unit': row['unit'], 'facet': facet['ref'], 'code': 'no_retained_witness',
                             'reason': 'No approved item has a retained, independently approved witness for this source field.'})
    result['coverage_gaps'] = gaps
    result['source_inventory_sha256'] = digest(result['source_units'])
    return result
