"""Read-only, source-bound diagnostics for an L1 exploration graph.

These checks measure record coverage and bounded graph reachability, not
semantic accuracy or the choices a model explorer would make. Probes are
supplied explicitly by a caller and bound to an immutable source version;
this module never manufactures gold questions or changes L1/L2 records.
"""
from __future__ import annotations

from collections import Counter, defaultdict, deque
import re

from .answer_growth import canonical, digest
from .maintenance import _navigation, _node
from .navigation import build_navigation
from .types import ExplorationEdge

CONTRACT = 'sennmem-l1-quality-audit-v1'
GROUNDING_EXPORT_CONTRACT = 'sennmem-l1-grounding-export-v1'
GROUNDING_CONTRACT = 'sennmem-l1-grounding-v2'
SIMPLE_GROUNDING_CONTRACT = 'sennmem-l1-simple-grounding-v2'
_SIMPLE_GROUNDING_CONTRACTS = {'sennmem-l1-simple-grounding-v1', SIMPLE_GROUNDING_CONTRACT}
PROBE_CONTRACT = 'sennmem-l1-quality-probes-v1'
_KINDS = ('episode', 'concept', 'association')
_LINK_FIELDS = {'who': 'Who', 'where': 'Where', 'when': 'When', 'why': 'Why',
                'equivalent': 'equivalent', 'opposite': 'opposite'}


def _text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{field} must be nonempty text')
    return value


def _sha(value, field):
    if not isinstance(value, str) or re.fullmatch('[0-9a-f]{64}', value) is None:
        raise ValueError(f'{field} must be a lowercase SHA256 digest')
    return value


def _rows(value, field):
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise ValueError(f'{field} must be an array of objects')
    return value


def _unique_strings(value, field, *, nonempty=False):
    if (not isinstance(value, list) or (nonempty and not value)
            or any(not isinstance(item, str) or not item.strip() for item in value)
            or len(set(value)) != len(value)):
        raise ValueError(f'{field} must contain unique nonempty IDs')
    return value


def _inventory(grounding, document):
    if grounding is None:
        return None
    if not isinstance(grounding, dict) or grounding.get('contract') != GROUNDING_EXPORT_CONTRACT:
        raise ValueError('Unsupported grounding export contract')
    _sha(grounding.get('source_version'), 'Grounding source_version')
    if grounding.get('document_sha256') != digest(document):
        raise ValueError('Grounding document_sha256 does not bind this L1 document')
    inventory = {}
    for row in _rows(grounding.get('source_inventory'), 'Grounding source_inventory'):
        kind = row.get('target_kind')
        if kind not in _KINDS:
            raise ValueError('Source inventory target_kind is unsupported')
        key = (kind, _text(row.get('target_id'), 'Source inventory target_id'))
        if key in inventory:
            raise ValueError('Source inventory repeats a typed target')
        inventory[key] = _sha(row.get('record_sha256'), 'Source inventory record_sha256')
    return inventory


class _Targets:
    def __init__(self, inventory):
        self.inventory = inventory

    def get_concept(self, identifier):
        if self.inventory is not None and ('concept', identifier) not in self.inventory:
            raise KeyError(identifier)

    def get_episode(self, identifier):
        if self.inventory is not None and ('episode', identifier) not in self.inventory:
            raise KeyError(identifier)


def _duplicates(nodes):
    groups = defaultdict(list)
    for node in nodes.values():
        # Exact text and scope only. No vector or language-normalization
        # heuristic is promoted to an equivalence assertion.
        groups[canonical({'kind': node.kind, 'label': node.label, 'scope': node.scope,
                          'description': node.description})].append(node.id)
    return [sorted(values) for _, values in sorted(groups.items()) if len(values) > 1]


def _component_sizes(adjacency):
    remaining, sizes = set(adjacency), []
    while remaining:
        queue = [min(remaining)]
        remaining.remove(queue[0])
        count = 0
        while queue:
            current = queue.pop()
            count += 1
            for edge in adjacency[current]:
                if edge.target_id in remaining:
                    remaining.remove(edge.target_id)
                    queue.append(edge.target_id)
        sizes.append(count)
    return sorted(sizes, reverse=True)


def _record_coverage(document, inventory):
    if inventory is None:
        return {'status': 'source_inventory_not_supplied', 'semantic_coverage_measured': False}
    linked = {(row['target_kind'], row['target_id']) for row in document['hardlinks']}
    by_kind = {}
    for kind in ('episode', 'concept'):
        identifiers = sorted(key[1] for key in inventory if key[0] == kind)
        missing = [identifier for identifier in identifiers if (kind, identifier) not in linked]
        by_kind[kind] = {'total': len(identifiers), 'with_direct_hardlink': len(identifiers) - len(missing),
                         'without_direct_hardlink': missing}
    return {'status': 'source_inventory_checked', 'semantic_coverage_measured': False, 'by_kind': by_kind,
            'meaning': 'A record having a hardlink does not establish coverage of its semantic content.'}


def _quote(locator, units, *, empty_field_ok=False):
    if not isinstance(locator, dict) or locator.get('unit') not in units:
        raise ValueError('Grounding locator has an absent source unit')
    quote = locator.get('quote')
    if not (empty_field_ok and not units[locator['unit']]['value'].strip()
            and quote == units[locator['unit']]['value']):
        _text(quote, 'Grounding quote')
    if quote not in units[locator['unit']]['value']:
        raise ValueError('Grounding quote is not an exact substring of its source unit')


def _grounding_summary(grounding, inventory, document, nodes):
    if grounding is not None:
        contracts = {row.get('grounding', {}).get('contract')
                     for row in _rows(grounding.get('windows'), 'Grounding windows')}
        if grounding.get('construction_profile') == 'simple' or contracts & _SIMPLE_GROUNDING_CONTRACTS:
            if contracts - _SIMPLE_GROUNDING_CONTRACTS:
                raise ValueError('Simple and research grounding contracts cannot be mixed in one export')
            return _simple_grounding_summary(grounding, inventory, document, nodes)
    edge_by_id = {row['id']: row for row in document['exploration_edges']}
    link_by_id = {row['id']: row for row in document['hardlinks']}
    binding_keys = {(node.id, part['node_id'], part['role']) for node in nodes.values()
                    if node.structure for part in node.structure['participants']}
    if grounding is None:
        return ({'status': 'not_supplied', 'semantic_accuracy': 'not_measured'},
                {'status': 'not_supplied', 'hardlinks': {'total': len(link_by_id)},
                 'exploration_edges': {'total': len(edge_by_id)},
                 'structural_bindings': {'total': len(binding_keys)}})
    legacy = _unique_strings(grounding.get('seed_legacy_links', []), 'seed_legacy_links')
    if any(key not in link_by_id and key not in edge_by_id for key in legacy):
        raise ValueError('A seed_legacy_links ID is absent from the L1 document')
    windows = _rows(grounding.get('windows'), 'Grounding windows')
    seen_windows, witnessed_links, witnessed_edges, witnessed_bindings = set(), set(), set(), set()
    facets, statuses = Counter(), Counter()
    unit_count = review_count = missing_count = gap_count = negative_count = 0
    witness_count = retained_count = empty_count = retained_facets = 0
    window_summaries = []
    for window in windows:
        window_id = _text(window.get('window'), 'Grounding window')
        if window_id in seen_windows:
            raise ValueError('Grounding repeats a window')
        seen_windows.add(window_id)
        value = window.get('grounding')
        if not isinstance(value, dict) or value.get('contract') != GROUNDING_CONTRACT:
            raise ValueError('Unsupported per-window grounding contract')
        status = value.get('semantic_status')
        if status not in ('unreviewed_not_gold', 'model_reviewed_not_gold'):
            raise ValueError('Unknown grounding semantic_status')
        statuses[status] += 1
        units = {}
        for unit in _rows(value.get('source_units'), 'Grounding source_units'):
            ref = _text(unit.get('ref'), 'Source unit ref')
            if ref in units:
                raise ValueError('Grounding repeats a source unit ref')
            if unit.get('record_kind') not in _KINDS:
                raise ValueError('Source unit record_kind is unsupported')
            key = (unit['record_kind'], _text(unit.get('record_id'), 'Source unit record_id'))
            if key not in inventory or unit.get('record_sha256') != inventory[key]:
                raise ValueError('Source unit is not bound to the source inventory record hash')
            _text(unit.get('field'), 'Source unit field')
            _text(unit.get('record_ref'), 'Source unit record_ref')
            if not isinstance(unit.get('value'), str):
                raise ValueError('Source unit value must be text')
            _unique_strings(unit.get('episode_refs'), 'Source unit episode_refs')
            units[ref] = unit
        if status == 'model_reviewed_not_gold' and value.get('source_inventory_sha256') != digest(
                value['source_units']):
            raise ValueError('Grounding source_inventory_sha256 does not bind its source units')
        coverage_refs = set()
        facet_refs = set()
        for row in _rows(value.get('source_coverage'), 'Grounding source_coverage'):
            ref = row.get('unit')
            if ref not in units or ref in coverage_refs:
                raise ValueError('Source coverage needs one row per known source unit')
            coverage_refs.add(ref)
            for facet in _rows(row.get('facets'), 'Source coverage facets'):
                facet_ref = _text(facet.get('ref'), 'Source facet ref')
                if facet_ref in facet_refs:
                    raise ValueError('Source coverage repeats a facet ref')
                facet_refs.add(facet_ref)
                _quote({'unit': ref, 'quote': facet.get('quote')}, units, empty_field_ok=True)
                facet_status = facet.get('status')
                if facet_status not in ('represented', 'not_indexable', 'deferred'):
                    raise ValueError('Unknown source coverage facet status')
                if not units[ref]['value'].strip() and facet_status != 'not_indexable':
                    raise ValueError('Empty source fields must be explicitly not_indexable')
                items = _unique_strings(facet.get('items'), 'Source facet items')
                if (facet_status == 'represented') != bool(items):
                    raise ValueError('Only represented source facets may name proposal items')
                facets[facet_status] += 1
        if coverage_refs != set(units):
            raise ValueError('Source coverage does not cover its source unit inventory')
        review_refs = set()
        missing, negative = 0, 0
        for row in _rows(value.get('reviewed_coverage', []), 'Grounding reviewed_coverage'):
            ref = row.get('unit')
            if ref not in units or ref in review_refs or type(row.get('approved')) is not bool:
                raise ValueError('Reviewed coverage needs unique source units and boolean judgements')
            review_refs.add(ref)
            negative += row['approved'] is False
            if row['approved'] and row.get('missing_facets'):
                raise ValueError('Approved source coverage cannot include missing facets')
            for gap in _rows(row.get('missing_facets'), 'Reviewed missing_facets'):
                _quote({'unit': ref, 'quote': gap.get('quote')}, units)
                missing += 1
        if status == 'model_reviewed_not_gold' and review_refs != set(units):
            raise ValueError('Model-reviewed grounding lacks exhaustive source-side review')
        decisions = {}
        for row in _rows(value.get('witness_verdicts', []), 'Grounding witness_verdicts'):
            ref = _text(row.get('witness'), 'Witness verdict ref')
            if ref in decisions or type(row.get('approved')) is not bool:
                raise ValueError('Witness verdicts require unique refs and boolean decisions')
            decisions[ref] = row['approved']
        seen_witnesses, retained_hardlink_witnesses = set(), []
        for witness in _rows(value.get('witnesses'), 'Grounding witnesses'):
            ref = _text(witness.get('ref'), 'Witness ref')
            if ref in seen_witnesses:
                raise ValueError('Grounding repeats a witness ref')
            seen_witnesses.add(ref)
            locators = _rows(witness.get('locators'), 'Witness locators')
            if not locators:
                raise ValueError('A grounding witness requires source locators')
            for locator in locators:
                _quote(locator, units)
                if witness.get('episode') not in units[locator['unit']]['episode_refs']:
                    raise ValueError('Witness locator does not belong to its bound episode')
            witness_count += 1
            retained = witness.get('retained', False)
            if type(retained) is not bool:
                raise ValueError('Witness retained must be boolean')
            if not retained:
                # Rejected/dropped evidence is part of the immutable audit
                # history, but its proposed edge need not exist in the final graph.
                continue
            if status != 'model_reviewed_not_gold' or decisions.get(ref) is not True:
                raise ValueError('Retained witnesses require an independent approved witness verdict')
            retained_count += 1
            field = witness.get('field')
            identifier = _text(witness.get('existing_graph_id') or witness.get('graph_id'), 'Witness graph_id')
            owner_id = _text(witness.get('node_id'), 'Witness node_id')
            target_id = _text(witness.get('target_id'), 'Witness target_id')
            if field in ('episodes', 'concepts'):
                row = link_by_id.get(identifier)
                if (row is None or row['target_kind'] != field[:-1]
                        or row['abstract_id'] != owner_id or row['target_id'] != target_id
                        or witness.get('target_kind') != row['target_kind']):
                    raise ValueError('Hardlink witness does not identify a matching native hardlink')
                if not any(unit['record_kind'] == row['target_kind'] and unit['record_id'] == target_id
                           and unit.get('record_ref') == witness.get('target') for unit in units.values()):
                    raise ValueError('Hardlink witness target is not bound to its source unit inventory')
                witnessed_links.add(identifier)
                retained_hardlink_witnesses.append(witness)
            elif field in _LINK_FIELDS:
                row = edge_by_id.get(identifier)
                if (row is None or row['relation'] != _LINK_FIELDS[field]
                        or row['source_id'] != owner_id or row['target_id'] != target_id
                        or witness.get('relation') != row['relation']):
                    raise ValueError('Edge witness does not identify a matching native exploration edge')
                witnessed_edges.add(identifier)
            elif field == 'participant':
                key = (identifier, target_id, witness.get('role'))
                if key not in binding_keys or identifier != owner_id:
                    raise ValueError('Participant witness does not identify a structural binding')
                witnessed_bindings.add(key)
            else:
                raise ValueError('Grounding witness has an unsupported field')
        if status == 'model_reviewed_not_gold' and seen_witnesses != set(decisions):
            raise ValueError('Model-reviewed grounding lacks exhaustive witness decisions')
        if status == 'model_reviewed_not_gold':
            for row in value['source_coverage']:
                for facet in row['facets']:
                    expected_items = [item for item in facet['items'] if any(
                        witness['item'] == item
                        and (witness['field'] == 'episodes'
                             or units[row['unit']].get('concept_ref') == witness.get('target'))
                        and any(locator['unit'] == row['unit'] and facet['quote'] in locator['quote']
                                for locator in witness['locators'])
                        for witness in retained_hardlink_witnesses)]
                    actual_items = _unique_strings(facet.get('retained_items'), 'Facet retained_items')
                    if actual_items != expected_items:
                        raise ValueError('Facet retained_items differ from its retained direct hardlink witnesses')
                    retained_facets += bool(actual_items)
        gaps = _rows(value.get('coverage_gaps', []), 'Grounding coverage_gaps')
        unit_count += len(units)
        empty_count += sum(not unit['value'].strip() for unit in units.values())
        review_count += len(review_refs)
        missing_count += missing
        negative_count += negative
        gap_count += len(gaps)
        window_summaries.append({'window': window_id, 'semantic_status': status,
                                 'source_units': len(units), 'reviewed_units': len(review_refs),
                                 'reviewer_missing_facets': missing, 'negative_coverage_reviews': negative,
                                 'reported_coverage_gaps': len(gaps)})
    def witness_counts(all_ids, witnessed):
        return {'total': len(all_ids), 'with_source_locator_witness': len(witnessed),
                'without_source_locator_witness': sorted(set(all_ids) - witnessed),
                'seed_legacy_without_v2_witness': sorted((set(all_ids) & set(legacy)) - witnessed)}
    summary = {'status': 'bound_ledger_checked', 'semantic_accuracy': 'not_measured',
               'semantic_status_windows': dict(statuses), 'source_unit_occurrences': unit_count,
               'empty_source_unit_occurrences': empty_count,
               'proposed_facets_by_status': dict(facets), 'independently_reviewed_unit_occurrences': review_count,
               'facets_with_retained_direct_witness': retained_facets,
               'reviewer_missing_facets': missing_count, 'negative_coverage_reviews': negative_count,
               'reported_coverage_gaps': gap_count, 'windows': window_summaries,
               'meaning': 'Counts preserve model claims and independent model review; neither is human gold.'}
    witnesses = {'status': 'source_locators_checked', 'semantic_support_measured': False,
                 'proposed_witness_occurrences': witness_count,
                 'retained_reviewed_witness_occurrences': retained_count,
                 'source_field_replay': 'not_performed; supplied producer ledger bound to inventory hashes',
                 'hardlinks': witness_counts(link_by_id, witnessed_links),
                 'exploration_edges': witness_counts(edge_by_id, witnessed_edges),
                 'structural_bindings': {'total': len(binding_keys),
                    'with_source_locator_witness': len(witnessed_bindings),
                    'without_source_locator_witness': [dict(zip(('owner_id', 'target_id', 'role'), key))
                        for key in sorted(binding_keys - witnessed_bindings)]}}
    return summary, witnesses


def _simple_grounding_summary(grounding, inventory, document, nodes):
    """Check record references and retained graph objects without inventing field coverage.

    A simple review approves an item and its retained links together. These
    record citations are deliberately distinct from independently reviewed
    quotes for every link in the research contract.
    """
    edges = {row['id']: row for row in document['exploration_edges']}
    hardlinks = {row['id']: row for row in document['hardlinks']}
    bindings = {(node.id, part['node_id'], part['role']) for node in nodes.values()
                if node.structure for part in node.structure['participants']}
    legacy = _unique_strings(grounding.get('seed_legacy_links', []), 'seed_legacy_links')
    if set(legacy) - (set(edges) | set(hardlinks)):
        raise ValueError('A seed_legacy_links ID is absent from the L1 document')
    seen_windows, referenced_links, referenced_edges, referenced_bindings = set(), set(), set(), set()
    item_statuses, link_statuses = Counter(), Counter()
    records_count, source_refs_count, reviewed_refs_count = 0, 0, 0
    summaries = []
    for window in _rows(grounding.get('windows'), 'Grounding windows'):
        window_id = _text(window.get('window'), 'Grounding window')
        if window_id in seen_windows:
            raise ValueError('Grounding repeats a window')
        seen_windows.add(window_id)
        value = window.get('grounding')
        if not isinstance(value, dict) or value.get('contract') not in _SIMPLE_GROUNDING_CONTRACTS:
            raise ValueError('Unsupported simple grounding contract')
        proposal_locality_required = value['contract'] == 'sennmem-l1-simple-grounding-v1'
        if value.get('window') != window_id:
            raise ValueError('Simple grounding window does not match its export row')
        if (value.get('semantic_status') != 'model_reviewed_not_gold'
                or value.get('semantic_completeness_assessed') is not False
                or value.get('coverage_semantics') != 'episode_assignment_only'):
            raise ValueError('Simple grounding must not claim source-field completeness')
        _sha(value.get('request_sha256'), 'Simple grounding request_sha256')
        source_records = _rows(value.get('source_records'), 'Simple grounding source_records')
        if value.get('source_records_sha256') != digest(source_records):
            raise ValueError('Simple source_records_sha256 does not bind its record inventory')
        records, typed_records = {}, set()
        for row in source_records:
            ref = _text(row.get('ref'), 'Source record ref')
            key = (row.get('record_kind'), _text(row.get('record_id'), 'Source record record_id'))
            if ref in records or key in typed_records:
                raise ValueError('Simple grounding repeats a source record or reference')
            if key not in inventory or row.get('record_sha256') != inventory[key]:
                raise ValueError('Simple source record is not bound to the source inventory record hash')
            if not isinstance(row.get('fields'), dict) or not row['fields']:
                raise ValueError('Simple source record needs its complete producer semantic fields')
            _unique_strings(row.get('episode_refs'), 'Source record episode_refs')
            records[ref] = row
            typed_records.add(key)
        for row in records.values():
            for episode in row['episode_refs']:
                if episode not in records or records[episode]['record_kind'] != 'episode':
                    raise ValueError('Simple source record has an absent episode context')
        records_count += len(records)

        def refs(row, name, *, nonempty=True):
            result = _unique_strings(row.get(name), f'Simple {name}', nonempty=nonempty)
            if set(result) - set(records):
                raise ValueError('Simple item/link cites an absent source record')
            return result

        items = {}
        for row in _rows(value.get('items'), 'Simple grounding items'):
            item = _text(row.get('item'), 'Simple item ref')
            if item in items:
                raise ValueError('Simple grounding repeats a reviewed item')
            status = row.get('status')
            if status not in ('approved', 'rejected', 'excluded_by_dependency'):
                raise ValueError('Simple grounding has an unsupported item status')
            source_refs = refs(row, 'source_refs')
            reviewed_refs = refs(row, 'reviewed_source_refs', nonempty=status == 'approved')
            node_id = _text(row.get('node_id'), 'Simple item node_id')
            if status == 'approved' and node_id not in nodes:
                raise ValueError('An approved simple item is absent from the L1 document')
            source_refs_count += len(source_refs)
            reviewed_refs_count += len(reviewed_refs)
            item_statuses[status] += 1
            items[item] = row
        seen_links = set()
        for row in _rows(value.get('links'), 'Simple grounding links'):
            status = row.get('status')
            if status not in ('retained', 'dropped', 'rejected', 'excluded_by_dependency'):
                raise ValueError('Simple grounding has an unsupported link status')
            owner = items.get(row.get('item'))
            if owner is None or row.get('node_id') != owner['node_id']:
                raise ValueError('Simple link does not belong to its reviewed item')
            source_refs = refs(row, 'source_refs', nonempty=proposal_locality_required)
            reviewed_refs = refs(row, 'reviewed_source_refs', nonempty=status == 'retained')
            if (set(source_refs) - set(owner['source_refs'])
                    or set(reviewed_refs) - set(owner['reviewed_source_refs'])):
                raise ValueError('Simple link citations differ from its reviewed owner item')
            field, target_id = row.get('field'), _text(row.get('target_id'), 'Simple link target_id')
            key = (row['item'], field, target_id, row.get('role', ''))
            if key in seen_links:
                raise ValueError('Simple grounding repeats a proposed link')
            seen_links.add(key)
            link_statuses[status] += 1
            if status != 'retained':
                continue
            if owner['status'] != 'approved':
                raise ValueError('Retained simple links require an approved owner item')
            identifier = _text(row.get('graph_id'), 'Simple link graph_id')
            if field in ('episodes', 'concepts'):
                target_kind = field[:-1]
                link = hardlinks.get(identifier)
                if (link is None or link['target_kind'] != target_kind or link['target_id'] != target_id
                        or link['abstract_id'] != owner['node_id']):
                    raise ValueError('Simple hardlink does not identify a matching native hardlink')
                if (target_kind, target_id) not in typed_records:
                    raise ValueError('Simple hardlink target is absent from its source records')
                target_ref = row.get('target')
                target_record = records.get(target_ref)
                if (target_record is None or target_record['record_kind'] != target_kind
                        or target_record['record_id'] != target_id):
                    raise ValueError('Simple hardlink short reference does not bind its target')
                # Version 1 required both proposal and review locality. Version
                # 2 records a missing proposer locator honestly as []; retained
                # reviewer locality remains mandatory. Present proposer locators
                # must still support their purported hardlink.
                cited_groups = (source_refs, reviewed_refs) if source_refs or proposal_locality_required else (reviewed_refs,)
                for cited in cited_groups:
                    if target_kind == 'episode':
                        supported = any(target_ref in records[ref]['episode_refs'] for ref in cited)
                    else:
                        supported = any(records[ref].get('concept_ref') == target_ref for ref in cited)
                    if not supported:
                        raise ValueError('Simple hardlink lacks a local cited source record')
                referenced_links.add(identifier)
            elif field in _LINK_FIELDS:
                edge = edges.get(identifier)
                if (edge is None or edge['relation'] != _LINK_FIELDS[field]
                        or edge['source_id'] != owner['node_id'] or edge['target_id'] != target_id):
                    raise ValueError('Simple edge does not identify a matching native exploration edge')
                referenced_edges.add(identifier)
            elif field == 'participant':
                binding = (owner['node_id'], target_id, row.get('role'))
                if identifier != owner['node_id'] or binding not in bindings:
                    raise ValueError('Simple participant does not identify a structural binding')
                referenced_bindings.add(binding)
            else:
                raise ValueError('Simple grounding link has an unsupported field')
        summaries.append({'window': window_id, 'source_records': len(records), 'reviewed_items': len(items),
                          'semantic_status': 'model_reviewed_not_gold'})

    def counts(all_ids, referenced):
        return {'total': len(all_ids), 'with_reviewed_item_source_references': len(referenced),
                'without_reviewed_item_source_references': sorted(set(all_ids) - referenced),
                'seed_legacy_without_simple_references': sorted((set(all_ids) & set(legacy)) - referenced)}

    return ({'status': 'source_reference_ledger_checked', 'semantic_accuracy': 'not_measured',
             'semantic_completeness_assessed': False, 'coverage_semantics': 'episode_assignment_only',
             'source_record_occurrences': records_count, 'items_by_status': dict(item_statuses),
             'proposal_source_reference_occurrences': source_refs_count,
             'reviewed_source_reference_occurrences': reviewed_refs_count, 'windows': summaries,
             'meaning': 'Item-level model review and record references; no source-field coverage claims.'},
            {'status': 'reviewed_item_source_references_checked', 'semantic_support_measured': False,
             'independent_link_verdicts': False, 'links_by_status': dict(link_statuses),
             'source_field_replay': 'not_performed; supplied producer records bound to inventory hashes',
             'hardlinks': counts(hardlinks, referenced_links), 'exploration_edges': counts(edges, referenced_edges),
             'structural_bindings': {'total': len(bindings),
                'with_reviewed_item_source_references': len(referenced_bindings),
                'without_reviewed_item_source_references': [dict(zip(('owner_id', 'target_id', 'role'), key))
                    for key in sorted(bindings - referenced_bindings)]}})


def _probes(probes, grounding, inventory, nodes):
    if probes is None:
        return []
    if grounding is None:
        raise ValueError('Explicit probes require a source-bound grounding export')
    if (not isinstance(probes, dict) or probes.get('contract') != PROBE_CONTRACT
            or probes.get('source_version') != grounding['source_version']):
        raise ValueError('Probe contract/source_version does not match the source inventory')
    result, seen = [], set()
    for row in _rows(probes.get('probes'), 'Probes'):
        identifier = _text(row.get('id'), 'Probe id')
        if identifier in seen:
            raise ValueError('Probe IDs must be unique')
        seen.add(identifier)
        entries = _unique_strings(row.get('entry_ids'), 'Probe entry_ids', nonempty=True)
        if any(entry not in nodes for entry in entries):
            raise ValueError('Probe entry is absent from the L1 graph')
        targets = []
        for target in _rows(row.get('required_targets'), 'Probe required_targets'):
            key = (target.get('target_kind'), _text(target.get('target_id'), 'Probe target_id'))
            if key[0] not in ('concept', 'episode'):
                raise ValueError('Probe direct targets must be concept or episode; associations have no native hardlink')
            if key not in inventory:
                raise ValueError('Probe required target is absent from the source inventory')
            if key in targets:
                raise ValueError('Probe repeats a typed required target')
            targets.append(key)
        if not targets:
            raise ValueError('Probe requires at least one explicit source target')
        result.append((identifier, entries, targets))
    return result


def _walk_probe(identifier, entries, targets, adjacency, links, *, max_hops, max_expansions):
    queue = deque(entries)
    parent = {entry: None for entry in entries}
    depths = {entry: 0 for entry in entries}
    visited, depth_blocked, found = set(), set(), {}
    max_branching = max_walks = 0
    while queue and len(visited) < max_expansions:
        current = queue.popleft()
        visited.add(current)
        for link in links[current]:
            key = (link['target_kind'], link['target_id'])
            if key in targets and key not in found:
                found[key] = (current, link['id'])
        neighbors = adjacency[current]
        max_walks = max(max_walks, len(neighbors))
        max_branching = max(max_branching, len({edge.target_id for edge in neighbors}))
        for edge in neighbors:
            target = edge.target_id
            if target in parent:
                continue
            if depths[current] == max_hops:
                depth_blocked.add(target)
                continue
            parent[target] = (current, edge)
            depths[target] = depths[current] + 1
            depth_blocked.discard(target)
            queue.append(target)
    blocked = depth_blocked - set(parent)
    frontier_complete = not queue and not blocked
    results = []
    for kind, target_id in targets:
        row = {'target_kind': kind, 'target_id': target_id}
        match = found.get((kind, target_id))
        if match is None:
            row.update(status='unreachable' if frontier_complete else 'not_reached_within_budget',
                       reachable=False if frontier_complete else None, shortest_hops=None,
                       node_path=[], navigation_path=[], hardlink_id=None)
        else:
            current, hardlink_id = match
            node_path, navigation_path = [current], []
            while parent[current] is not None:
                previous, edge = parent[current]
                node_path.append(previous)
                navigation_path.append(edge.to_dict())
                current = previous
            row.update(status='reachable', reachable=True, shortest_hops=len(navigation_path),
                       node_path=list(reversed(node_path)), navigation_path=list(reversed(navigation_path)),
                       hardlink_id=hardlink_id)
        results.append(row)
    return {'id': identifier, 'entry_ids': entries, 'required_targets': results,
            'all_required_reached': len(found) == len(targets), 'frontier_complete': frontier_complete,
            'expanded_nodes': len(visited), 'discovered_nodes': len(parent),
            'pending_nodes': list(queue), 'hop_boundary_nodes': sorted(blocked),
            'expansion_limit_reached': bool(queue), 'hop_limit_reached': bool(blocked),
            'max_distinct_neighbor_branching': max_branching, 'max_navigation_candidates': max_walks}


def audit(document, grounding=None, probes=None, *, max_hops=8, max_expansions=1000):
    """Validate and report diagnostics without writes, model calls or implicit probes.

    ``grounding`` is a source/hash-bound ``sennmem-l1-grounding-export-v1``
    ledger. ``probes`` is ``{contract: PROBE_CONTRACT, source_version, probes:
    [{id, entry_ids, required_targets: [{target_kind, target_id}]}]}``. A
    reachable result is topological only: no model relevance gate or L2
    diffusion is simulated. Missing required evidence is called unreachable
    only after exhausting the reachable frontier under the given budgets.
    """
    if type(max_hops) is not int or max_hops < 0 or type(max_expansions) is not int or max_expansions < 1:
        raise ValueError('Audit max_hops must be nonnegative and max_expansions positive integers')
    inventory = _inventory(grounding, document)
    normalized = _navigation(document, _Targets(inventory))
    nodes = {row['id']: _node(row) for row in normalized['index_nodes']}
    edges = [ExplorationEdge(**row) for row in normalized['exploration_edges']]
    adjacency = build_navigation(nodes, edges)
    # Stable tie-breaking makes shortest paths and budget comparisons replayable.
    adjacency = {key: sorted(value, key=lambda edge: (edge.target_id, edge.kind, edge.id))
                 for key, value in adjacency.items()}
    links = defaultdict(list)
    for row in normalized['hardlinks']:
        links[row['abstract_id']].append(row)
    ledger, witnesses = _grounding_summary(grounding, inventory, normalized, nodes)
    supplied_probes = _probes(probes, grounding, inventory, nodes)
    reports = [_walk_probe(identifier, entries, targets, adjacency, links,
                          max_hops=max_hops, max_expansions=max_expansions)
               for identifier, entries, targets in supplied_probes]
    duplicates = _duplicates(nodes)
    return {'contract': CONTRACT, 'document_sha256': digest(document),
            'source_version': grounding['source_version'] if grounding else None,
            'structural': {'valid': True, 'source_targets_checked': inventory is not None,
                'counts': {key: len(value) for key, value in normalized.items()},
                'walk_component_sizes': _component_sizes(adjacency),
                'isolated_node_ids': sorted(key for key, value in adjacency.items() if not value),
                'max_distinct_neighbor_branching': max((len({edge.target_id for edge in value})
                                                       for value in adjacency.values()), default=0),
                'max_navigation_candidates': max(map(len, adjacency.values()), default=0),
                'global_connectivity_required': False},
            'record_coverage': _record_coverage(normalized, inventory), 'coverage_ledger': ledger,
            'link_witnesses': witnesses,
            'duplicate_definition_candidates': {'groups': duplicates,
                'meaning': 'Identical definition text and scope are candidates, not proven semantic equivalence.'},
            'reachability': {'status': 'explicit_probes_evaluated' if probes is not None else 'no_probes_supplied',
                'max_hops': max_hops, 'max_expansions': max_expansions, 'probes': reports,
                'all_required_reached_count': sum(row['all_required_reached'] for row in reports),
                'frontier_complete_count': sum(row['frontier_complete'] for row in reports),
                'model_navigation_measured': False, 'semantic_accuracy': 'not_measured',
                'meaning': 'Bidirectional native/structural walks and direct hardlinks only; no model choices or L2 diffusion.'}}
