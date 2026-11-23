"""Reviewed, source-bound action frames for the abstract navigation index.

Source annotations and concrete records remain unchanged. A model proposes
subjectless semantic frames; a separate reviewer adjudicates both each frame
and exhaustive source coverage. Labels never determine action identity.
"""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing, nullcontext
from copy import deepcopy
from dataclasses import asdict, dataclass
import hashlib
import json
import logging
from pathlib import Path
import sqlite3
from threading import Event
import unicodedata

from .types import HardLink, IndexNode
from ._build_spool import JsonSpool
from ._build_scheduler import ordered_spooled_map
from ._l2_model_input import (FACTS_PACKET_CONTRACT, action_facts,
                              packet_profile as _packet_profile)


CONTRACT_VERSION = 'sennmem-action-index-annotated-v2'
REVIEW_CONTRACT_VERSION = 'sennmem-action-allocation-review-v3'
FACTS_CONTRACT_VERSION = 'sennmem-action-index-published-l2-facts-v1'
FACTS_REVIEW_CONTRACT_VERSION = 'sennmem-action-allocation-review-published-l2-facts-v1'
COVERAGE_SCOPE = 'annotated-action-v2'
FRAME_PREFIX = 'sennmem:action-frame:v2\n'
FACTS_BATCH_SOFT_CHARS = 60_000
FACTS_BATCH_RULE = 'published-l2-60k-soft-with-exact-legacy-replay-v1'
_TARGET_RULE = (
    'Coverage scope is annotated-action-v2. Only target_fields define what must be abstracted: '
    'an Episode targets annotation.action only; an action Concept targets its complete annotation.name '
    'and annotation.description together. Native records, citations and neighboring context ground and '
    'disambiguate these targets; their additional events do not enlarge coverage. Preserve every action '
    'directly expressed in the target definition, with its modality, polarity, conditions and distinctions. '
    'One frame may faithfully contain several related target actions; no separate node per verb is required. '
    'When targets explicitly describe apologizing, asking, pursuing or another act, keep that act explicit; '
    'a generic attitude such as regarding something as problematic does not preserve apologizing or asking. '
)
PLAN_PROMPT = (
    'Abstract every supplied source action into reusable actions without a concrete subject. Read the complete '
    'annotation, original native records, all source languages, citations and context. These are navigation '
    'abstractions, never new or modified L2 facts. ' + _TARGET_RULE +
    'Do not obtain an action by deleting names, splitting punctuation '
    'or copying a subject-bearing label. Represent the semantic predicate, unfilled participant roles, object '
    'constraints, polarity, modality and conditions explicitly. Preserve distinctions such as paying interest '
    'versus repaying principal, requesting versus completing a password change, hypotheses versus proved events, '
    'and analogies versus actual conduct. Names identifying the actor belong only to source evidence; action '
    'labels and role constraints must leave actor slots unfilled. Keep necessary target and condition semantics. '
    'Do not collapse actions merely because their labels match. Each action needs literal evidence from every '
    'assigned source, including a native semantic field or original citation rather than only the action '
    'annotation. Return fresh response-local action IDs and exhaustive coverage with a reason for every source_id. '
    'Evidence uses only the enumerated semantic field names: citation_index=-1 selects a native_record or '
    'annotation field; a nonnegative citation_index selects that item in the supplied citations array and '
    'field citation_text, citation_speaker or citation_original_text. Never invent nested field paths. '
    'A source may justify several actions. If an annotation does not describe a supported action, explicitly '
    'return no_action=true, no action IDs, and the source-grounded reason. Do not silently omit sources. '
    'The independent reviewer will judge every fixed frame and every coverage decision. Return only actions and coverage.'
)
REVIEW_PROMPT = (
    'Independently reconstruct the supplied source actions from their unchanged native records, complete source '
    'annotations, citations and context. ' + _TARGET_RULE +
    'Review every fixed action frame, frame-source allocation and source coverage decision. '
    'Approve a frame only if its label and semantic frame describe a reusable action with no concrete actor '
    'filled into the subject role, supported predicate, object constraints, polarity, modality and conditions. '
    'Literal quotations are locators, not semantic proof. Reject lost conditions, unsupported acts, copied '
    'subject-bearing labels and overgeneralization. A role constraint equal to the empty string leaves that '
    'role unfilled without additional restrictions; it is not a missing actor to invent. '
    'Every allocation candidate binds exactly one action_id to one source_id. Approve that allocation only '
    'when this frame semantically represents an action in that source target_fields definition, with correct '
    'conditions and modality. Source quotations must support both the frame and its allocation, not merely '
    'locate an unrelated action in a citation or context tail. An optional context-only action cannot be '
    'allocated to a Concept or Episode whose target definition does not contain that action. Inspect the '
    'referenced action proposal and exact source target_fields together; quotations alone are not semantic proof. '
    'Every approved allocation requires nonempty target_evidence locating the represented target action, '
    'and every such locator must name this allocation source_id and an exact target_fields field and quote. '
    'Reject a semantically wrong allocation even if the proposer can quote the entire unrelated target. '
    'Paying interest is not repaying principal; requesting is '
    'not completion, a hypothesis is not proof, and an analogy is not an actual event. For coverage, verify '
    'the complete target action definition is represented by the assigned frames, or independently confirm its '
    'explicit no_action reason. A rejected coverage decision must give target_evidence with source_id, an exact '
    'target_fields field name and a nonempty exact quote locating the lost target action or condition. '
    'Do not reject coverage for an additional act present only in grounding context or a citation tail. '
    'target_evidence may be empty for coverage approvals, rejected allocations and action-frame decisions. '
    'Return exactly one boolean approved '
    'decision, nonempty reason and target_evidence array for every candidate ID. Never rewrite candidates, '
    'invent evidence or modify L2.'
)
FACTS_PLAN_PROMPT = (
    'Abstract every supplied published L2 action into reusable actions without a concrete subject. '
    'The complete target_fields define the coverage requirement: an Episode targets annotation.action; '
    'an action Concept targets annotation.name and annotation.description together. Native summary, name '
    'and description and the complete neighboring L2 facts disambiguate these targets. Original source '
    'prose and citations are not supplied or re-audited; source_locator resolves the immutable originals. '
    'These are navigation abstractions, never new or modified L2 facts. Preserve every action in each target '
    'definition, its polarity, modality, conditions and distinctions. Do not enlarge coverage with additional '
    'events present only in context. Represent semantic predicate, unfilled participant roles, object constraints, '
    'polarity, modality and conditions explicitly. Names identifying concrete actors belong only in evidence; '
    'leave actor roles unfilled. Do not collapse distinct actions because labels match. Paying interest is not '
    'repaying principal; requesting is not completing; hypotheses are not proved events; analogies are not '
    'actual conduct. Each frame requires exact quotations from summary, name or description of every assigned '
    'native_record, with citation_index=-1. Do not cite omitted source_text or citations. Return fresh local '
    'action IDs and exhaustive coverage with a source-grounded reason for each source_id. A source may support '
    'several actions. If no action is supported, explicitly return no_action=true and no action IDs. '
    'A separate reviewer adjudicates every fixed frame, source allocation and coverage decision. '
    'Return only actions and coverage.'
)
FACTS_REVIEW_PROMPT = (
    'Independently reconstruct the actions expressed by the complete supplied published L2 target_fields '
    'and native summary, name, description and neighboring L2 facts. This is a review of L1 navigation '
    'abstractions against published L2, not an original-source re-audit: original prose and citations are '
    'not supplied. source_locator resolves the immutable originals. Review every fixed frame, frame-source '
    'allocation and source coverage decision. Only target_fields define required coverage: Episode '
    'annotation.action or action Concept annotation.name and annotation.description together. Additional '
    'context acts do not enlarge it. Approve a frame only when its predicate, object constraints, polarity, '
    'modality and conditions are supported and its actor role is unfilled. An empty role constraint leaves '
    'that role unrestricted; do not invent an actor. Literal quotations locate facts but do not prove semantic '
    'entailment. Reject lost conditions, unsupported acts, subject-bearing labels and overgeneralization. '
    'Review each allocation against its fixed frame and exact source target_fields. Context-only acts cannot '
    'be allocated to unrelated targets. Paying interest is not repaying principal; requesting is not completion; '
    'a hypothesis is not proof; an analogy is not an event. Approved allocations require nonempty target_evidence '
    'with this allocation source_id, exact target_fields field and exact quote. Coverage must represent the '
    'complete target action definition in the assigned frames, or justify no_action. Rejected coverage requires '
    'nonempty exact target_evidence locating its missing target action or condition. target_evidence may be empty '
    'for approved coverage, rejected allocations and frame decisions. Return exactly one boolean approved, '
    'nonempty reason and target_evidence array per candidate ID. Never rewrite candidates or modify L2.'
)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _id(*parts):
    return 'l1a:' + hashlib.sha256(_json([CONTRACT_VERSION, *parts]).encode()).hexdigest()


def _text(value, name):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'Action {name} must be nonempty text')
    return ' '.join(unicodedata.normalize('NFC', value).split())


def _object(properties):
    return {'type': 'object', 'additionalProperties': False, 'required': list(properties), 'properties': properties}


def action_schema(packet_profile='source_grounded'):
    _packet_profile(packet_profile)
    text = {'type': 'string'}
    strings = {'type': 'array', 'items': text}
    role = _object({'role': text, 'constraint': text})
    frame = _object({'predicate': text, 'roles': {'type': 'array', 'items': role},
                     'object_constraints': strings,
                     'polarity': {'type': 'string', 'enum': ['positive', 'negative', 'unspecified']},
                     'modality': {'type': 'string', 'enum': ['asserted', 'requested', 'planned', 'possible',
                                                           'hypothetical', 'questioned', 'denied', 'unspecified']},
                     'conditions': strings})
    evidence = _object({'source_id': text,
                        'field': {'type': 'string', 'enum': ['summary', 'source_text', 'name', 'description',
                            'action', 'title', 'citation_text', 'citation_speaker', 'citation_original_text']},
                        'citation_index': {'type': 'integer'}, 'quote': text})
    if packet_profile == 'published_l2_facts':
        evidence['properties']['field']['enum'] = ['summary', 'name', 'description']
        evidence['properties']['citation_index'] = {'type': 'integer', 'enum': [-1]}
    action = _object({'id': text, 'label': text, 'frame': frame, 'description': text, 'source_ids': strings,
                      'evidence': {'type': 'array', 'items': evidence}})
    coverage = _object({'source_id': text, 'action_ids': strings, 'no_action': {'type': 'boolean'}, 'reason': text})
    return _object({'actions': {'type': 'array', 'items': action},
                    'coverage': {'type': 'array', 'items': coverage}})


def review_schema():
    target_evidence = _object({'source_id': {'type': 'string'},
                               'field': {'type': 'string', 'enum': [
                                   'annotation.action', 'annotation.name', 'annotation.description']},
                               'quote': {'type': 'string'}})
    decision = _object({'candidate_id': {'type': 'string'}, 'approved': {'type': 'boolean'},
                        'reason': {'type': 'string'},
                        'target_evidence': {'type': 'array', 'items': target_evidence}})
    return _object({'decisions': {'type': 'array', 'items': decision}})


@dataclass(frozen=True)
class ActionIndexResult:
    index_nodes: tuple[IndexNode, ...]
    hardlinks: tuple[HardLink, ...]
    audit: dict


def _rows(db, query, parameters=()):
    cursor = db.execute(query, parameters)
    columns = [column[0] for column in cursor.description]
    return (dict(zip(columns, row)) for row in cursor)


def _citation_projection(citations):
    """Keep every cited source sentence/speaker while removing duplicate metadata.

    The immutable catalog retains the original citation objects, bound by their
    full hash in each packet. Record/language and list order resolve every
    projected quotation back to that exact original citation. Distinct original
    versus displayed text is retained; identical text is sent once.
    """
    result = []
    for citation in citations:
        if not isinstance(citation, dict):
            raise ValueError('Action citations must be original citation objects')
        row = {key: citation[key] for key in ('record_index', 'language', 'text', 'speaker_text')
               if key in citation}
        if any(key in row and not isinstance(row[key], str) for key in ('language', 'text', 'speaker_text')):
            raise ValueError('Action citation source text and language must be strings')
        if 'original_text' in citation and citation['original_text'] != citation.get('text'):
            row['original_text'] = citation['original_text']
        result.append(row)
    return result


def source_actions_from_catalog(store, catalog, *, packet_profile='source_grounded'):
    """Resolve original annotations through catalog L2 IDs, never old L1 stubs."""
    # Preserve the public list-returning inspection API. Build execution uses
    # this same complete generator through a sorted, disk-backed spool below.
    _packet_profile(packet_profile)
    packets = _source_actions_from_catalog(store, catalog)
    if packet_profile == 'published_l2_facts':
        packets = (action_facts(row) for row in packets)
    with JsonSpool(packets, sort_key=lambda row: row['source_id']) as rows:
        return list(rows)


def _source_actions_from_catalog(store, catalog):
    """Stream original annotations one block at a time, without all source prose."""
    episode_ids_all = {row[0] for row in store._db.execute('SELECT id FROM episodes')}
    concept_ids_all = {row[0] for row in store._db.execute('SELECT id FROM concepts')}
    context = (nullcontext(catalog) if isinstance(catalog, sqlite3.Connection) else
               closing(sqlite3.connect(Path(catalog).expanduser().resolve(strict=True).as_uri() + '?mode=ro', uri=True)))
    seen_episodes, seen_concepts = set(), set()
    with context as db:
        if ([tuple(row) for row in db.execute('PRAGMA integrity_check')] != [('ok',)]
                or db.execute('PRAGMA foreign_key_check').fetchall()):
            raise ValueError('Invalid action source catalog integrity')
        for block in _rows(db, 'SELECT block,metadata_json FROM blocks ORDER BY block'):
            mapping = {(row['table_name'], row['original_id']): row['global_id']
                       for row in _rows(db, 'SELECT table_name,original_id,global_id FROM row_ids WHERE block=?',
                                        (block['block'],))}
            metadata = json.loads(block['metadata_json'])
            if not isinstance(metadata.get('inventory'), list) or not isinstance(metadata.get('citations'), dict):
                raise ValueError('Action source catalog requires original inventory and citations')
            for row in metadata['inventory']:
                kind = row.get('output_kind')
                if kind not in {'episode', 'concept'}:
                    continue
                table = kind + 's'
                identifier = mapping.get((table, row.get('id')))
                records = episode_ids_all if kind == 'episode' else concept_ids_all
                seen = seen_episodes if kind == 'episode' else seen_concepts
                if identifier not in records or identifier in seen:
                    raise ValueError('Action annotation has a duplicate or missing native L2 mapping')
                seen.add(identifier)
                native = asdict(store.get_episode(identifier) if kind == 'episode' else store.get_concept(identifier))
                if kind == 'concept':
                    if row.get('name') != native['name']:
                        raise ValueError('Action catalog Concept differs from native L2')
                    if row.get('kind') != 'action':
                        continue
                    if row.get('description', '') != native['description']:
                        raise ValueError('Action catalog description differs from native L2')
                else:
                    _text(row.get('action'), 'source annotation')
                    if (not isinstance(row.get('title'), str) or not isinstance(row.get('records'), list)
                            or not row['records'] or any(type(value) is not int for value in row['records'])
                            or len(set(row['records'])) != len(row['records'])):
                        raise ValueError('Episode action requires original title and unique source records')
                    if row.get('summary') != native['summary']:
                        raise ValueError('Action catalog Episode differs from native L2')
                citations = metadata['citations'].get(row['id'])
                if not isinstance(citations, list) or not citations:
                    raise ValueError('Action source annotations require original citations')
                if kind == 'episode':
                    if {citation.get('record_index') for citation in citations} != set(row['records']):
                        raise ValueError('Episode action citations differ from annotated source records')
                    episode_ids = [identifier]
                else:
                    # The complete Concept and every one of its precise source
                    # citations are authoritative here. Repeating every full
                    # associated Episode would make a frequent action's packet
                    # grow without bound and duplicate unrelated source text.
                    episode_ids = []
                source = {'source_id': kind + ':' + identifier, 'target_kind': kind, 'target_id': identifier,
                          'coverage_scope': COVERAGE_SCOPE,
                          'target_fields': ({'annotation.action': row['action']} if kind == 'episode' else
                                            {'annotation.name': row['name'],
                                             'annotation.description': row.get('description', '')}),
                          'block': block['block'], 'annotation': deepcopy(row), 'native_record': native,
                          'citations': _citation_projection(citations),
                          'raw_citations_sha256': hashlib.sha256(_json(citations).encode()).hexdigest(),
                          'citation_locator': 'block + annotation.id + citation array index in original catalog',
                          'source': deepcopy(metadata.get('source', {})),
                          'context': []}
                if kind == 'concept':
                    associations = [dict(item) for item in store._db.execute(
                        'SELECT * FROM associations WHERE concept_id=? ORDER BY id', (identifier,))]
                    source['context'].append({'episode': None, 'associations': associations,
                                              'concepts': []})
                for episode_id in episode_ids:
                    links = [dict(item) for item in store._db.execute(
                        'SELECT * FROM associations WHERE episode_id=? ORDER BY id', (episode_id,))]
                    source['context'].append({'episode': None if kind == 'episode' else asdict(store.get_episode(episode_id)),
                        'associations': links,
                        'concepts': [asdict(store.get_concept(key)) for key in sorted({link['concept_id'] for link in links})]})
                yield source
    if seen_episodes != episode_ids_all or seen_concepts != concept_ids_all:
        raise ValueError('Incomplete action source catalog inventory')


def _backend(model, purpose):
    if not callable(getattr(model, 'request', None)):
        raise ValueError(f'Automatic action abstraction requires explicit {purpose}.request')
    if hasattr(model, 'purpose') and model.purpose != purpose:
        raise ValueError(f'Action abstraction requires configured {purpose}; fallback is forbidden')
    limit = getattr(model, 'request_max_chars', 200_000)
    if type(limit) is not int or limit < 12_000:
        raise ValueError('Action request_max_chars must be an integer of at least 12000')
    return limit


def _plan_payload(sources, packet_profile='source_grounded'):
    _packet_profile(packet_profile)
    if packet_profile == 'published_l2_facts':
        return {'task': 'abstract_l1_source_actions', 'purpose': 'main_extraction',
                'contract_version': FACTS_CONTRACT_VERSION, 'packet_contract': FACTS_PACKET_CONTRACT,
                'packet_profile': packet_profile, 'original_source_text_sent': False,
                '_system_prompt': FACTS_PLAN_PROMPT, '_output_schema': action_schema(packet_profile),
                'source_actions': sources}
    return {'task': 'abstract_l1_source_actions', 'purpose': 'main_extraction',
            'contract_version': CONTRACT_VERSION,
            '_system_prompt': PLAN_PROMPT, '_output_schema': action_schema(), 'source_actions': sources}


def _batches(sources, budget, packet_profile='source_grounded'):
    def packed():
        batch = []
        for source in sources:
            if len(_json(_plan_payload([source], packet_profile))) > budget:
                raise ValueError('A complete action source packet exceeds the bounded request; nothing was truncated')
            if batch and len(_json(_plan_payload([*batch, source], packet_profile))) > budget:
                yield batch
                batch = []
            batch.append(source)
        if batch:
            yield batch
    return JsonSpool(packed())


def _fact_batches(sources, budget, main_extraction):
    """Reuse exact completed legacy requests; shrink only uncompleted inputs.

    The original hard-bound partition is reconstructed first, so existing raw
    generation and independent-review receipts keep their exact request keys.
    A missing legacy reply is split only at complete source packet boundaries.
    The 60k target is soft: one complete source may exceed it while still
    satisfying the unchanged hard model request bound.
    """
    stats = {'rule': FACTS_BATCH_RULE, 'soft_target_chars': FACTS_BATCH_SOFT_CHARS,
             'legacy_hard_budget_chars': budget, 'legacy_batch_count': 0,
             'retained_cached_legacy_batches': 0, 'split_uncached_legacy_batches': 0,
             'oversized_single_source_batches': 0, 'output_batch_count': 0,
             'model_context_changed_for_split_batches': True,
             'source_packets_truncated': False}
    has_result = getattr(main_extraction, 'has_result', None)
    target = min(FACTS_BATCH_SOFT_CHARS, budget)

    def packed(legacy):
        for batch in legacy:
            stats['legacy_batch_count'] += 1
            if callable(has_result) and has_result(_plan_payload(batch, 'published_l2_facts')):
                stats['retained_cached_legacy_batches'] += 1
                stats['output_batch_count'] += 1
                yield batch
                continue
            selected, count = [], 0
            for source in batch:
                if selected and len(_json(_plan_payload([*selected, source], 'published_l2_facts'))) > target:
                    stats['output_batch_count'] += 1
                    count += 1
                    if len(selected) == 1 and len(_json(_plan_payload(selected, 'published_l2_facts'))) > target:
                        stats['oversized_single_source_batches'] += 1
                    yield selected
                    selected = []
                selected.append(source)
            if selected:
                stats['output_batch_count'] += 1
                count += 1
                if len(selected) == 1 and len(_json(_plan_payload(selected, 'published_l2_facts'))) > target:
                    stats['oversized_single_source_batches'] += 1
                yield selected
            if count > 1:
                stats['split_uncached_legacy_batches'] += 1

    # Full hard-bound preflight and all receipt probes precede any model call.
    with _batches(sources, budget, 'published_l2_facts') as legacy:
        result = JsonSpool(packed(legacy))
    result.batching = stats
    return result


def _keys(value, expected, name):
    if not isinstance(value, dict) or set(value) != set(expected):
        raise ValueError(f'Invalid action {name} fields')


def _strings(value, name, nonempty=False):
    if not isinstance(value, list) or (nonempty and not value):
        raise ValueError(f'Action {name} must be an array')
    result = [_text(row, name) for row in value]
    if len(set(result)) != len(result):
        raise ValueError(f'Action {name} must be unique')
    return result


def _validate(value, sources, *, program_rejections=None):
    """Validate the entire proposal; optionally record isolated grounding gaps.

    Only an absent literal quote or missing native/citation grounding may be
    quarantined.  The original frames and coverage remain intact, including
    all source allocations, and every other contract check still fails shut.
    """
    _keys(value, {'actions', 'coverage'}, 'proposal')
    if (not isinstance(value['actions'], list) or len(value['actions']) > 256
            or not isinstance(value['coverage'], list)):
        raise ValueError('Action proposal exceeds the bounded array contract')
    lookup = {row['source_id']: row for row in sources}
    actions, pending_rejections = {}, []
    for raw in value['actions']:
        _keys(raw, {'id', 'label', 'frame', 'description', 'source_ids', 'evidence'}, 'frame proposal')
        identifier = _text(raw['id'], 'local ID')
        if identifier != raw['id'] or identifier in actions:
            raise ValueError('Action local IDs must be unique exact text')
        frame = raw['frame']
        _keys(frame, {'predicate', 'roles', 'object_constraints', 'polarity', 'modality', 'conditions'}, 'semantic frame')
        normalized = {'predicate': _text(frame['predicate'], 'predicate'), 'roles': [],
                      'object_constraints': _strings(frame['object_constraints'], 'object constraints'),
                      'polarity': frame['polarity'], 'modality': frame['modality'],
                      'conditions': _strings(frame['conditions'], 'conditions')}
        if (not isinstance(frame['polarity'], str) or not isinstance(frame['modality'], str)
                or frame['polarity'] not in {'positive', 'negative', 'unspecified'}
                or frame['modality'] not in {'asserted', 'requested', 'planned', 'possible', 'hypothetical',
                                             'questioned', 'denied', 'unspecified'}
                or not isinstance(frame['roles'], list)):
            raise ValueError('Invalid action polarity, modality or participant roles')
        for role in frame['roles']:
            _keys(role, {'role', 'constraint'}, 'participant role')
            if not isinstance(role['constraint'], str):
                raise ValueError('Action role constraint must be text; empty text means no additional restriction')
            normalized['roles'].append({'role': _text(role['role'], 'role'),
                'constraint': ' '.join(unicodedata.normalize('NFC', role['constraint']).split())})
        if len({_json(row) for row in normalized['roles']}) != len(normalized['roles']):
            raise ValueError('Duplicate action participant role')
        source_ids = _strings(raw['source_ids'], 'source IDs', True)
        if not set(source_ids) <= set(lookup):
            raise ValueError('Action proposal cites an unknown source')
        if not isinstance(raw['evidence'], list) or (not raw['evidence'] and program_rejections is None):
            raise ValueError('Action frames require literal source evidence')
        grounded, absent_quote_sources = set(), set()
        for evidence in raw['evidence']:
            _keys(evidence, {'source_id', 'field', 'citation_index', 'quote'}, 'evidence')
            if not isinstance(evidence['source_id'], str) or not isinstance(evidence['field'], str):
                raise ValueError('Action evidence locators must be exact strings')
            source = lookup.get(evidence['source_id'])
            field, index, quote = evidence['field'], evidence['citation_index'], evidence['quote']
            if source is None or evidence['source_id'] not in source_ids or type(index) is not int:
                raise ValueError('Action evidence cites an unknown assigned source')
            _text(quote, 'evidence quote')
            if field in {'citation_text', 'citation_speaker', 'citation_original_text'}:
                if not 0 <= index < len(source.get('citations', [])):
                    raise ValueError('Action evidence citation index is absent')
                text = source['citations'][index].get({'citation_text': 'text', 'citation_speaker': 'speaker_text',
                                                       'citation_original_text': 'original_text'}[field])
            elif field in {'summary', 'source_text', 'name', 'description'} and index == -1:
                text = source['native_record'].get(field)
            elif field in {'action', 'title'} and index == -1:
                text = source.get('annotation', {}).get(field)
            else:
                raise ValueError('Action evidence must cite an original semantic source field')
            if text is not None and not isinstance(text, str):
                raise ValueError('Action original semantic source fields must be text')
            if not isinstance(text, str) or quote not in text:
                if program_rejections is None:
                    raise ValueError('Action evidence quote is absent from original source')
                absent_quote_sources.add(evidence['source_id'])
            elif field not in {'action', 'title'}:
                grounded.add(evidence['source_id'])
        if grounded != set(source_ids):
            if program_rejections is None:
                raise ValueError('Every action source requires original native or citation evidence')
        actions[identifier] = {**deepcopy(raw), 'frame': normalized,
                               'label': _text(raw['label'], 'label'),
                               'description': _text(raw['description'], 'description')}
        if absent_quote_sources or grounded != set(source_ids):
            pending_rejections.append({'raw_action_id': identifier,
                'source_ids': deepcopy(raw['source_ids']),
                'reason_code': 'literal_quote_absent' if absent_quote_sources else 'source_grounding_failed',
                'absent_quote_source_ids': sorted(absent_quote_sources),
                'ungrounded_source_ids': sorted(set(source_ids) - grounded)})
    coverage = {}
    used = defaultdict(set)
    for row in value['coverage']:
        _keys(row, {'source_id', 'action_ids', 'no_action', 'reason'}, 'source coverage')
        source_id = row['source_id']
        if not isinstance(source_id, str) or source_id not in lookup or source_id in coverage:
            raise ValueError('Action coverage must name each source exactly once')
        ids = _strings(row['action_ids'], 'coverage action IDs')
        if type(row['no_action']) is not bool or row['no_action'] != (not ids):
            raise ValueError('Action no_action must be a true boolean matching empty coverage')
        _text(row['reason'], 'coverage reason')
        for identifier in ids:
            if identifier not in actions or source_id not in actions[identifier]['source_ids']:
                raise ValueError('Action coverage references an unassigned action')
            used[identifier].add(source_id)
        coverage[source_id] = deepcopy(row)
    if set(coverage) != set(lookup):
        raise ValueError('Action coverage omitted an original source action')
    if any(used[key] != set(row['source_ids']) for key, row in actions.items()):
        raise ValueError('Action frame allocation differs from source coverage')
    if program_rejections is not None:
        program_rejections.extend(pending_rejections)
    return list(actions.values()), list(coverage.values())


def _review_payload(sources, actions, coverage, packet_profile='source_grounded'):
    _packet_profile(packet_profile)
    source_lookup = {row['source_id']: row for row in sources}
    candidates = ([{'id': 'action:' + row['id'], 'kind': 'action', 'proposal': row} for row in actions]
                  + [{'id': 'allocation:' + row['id'] + ':' + source_id, 'kind': 'allocation',
                      'proposal': {'action_id': row['id'], 'source_id': source_id,
                                   'target_fields': deepcopy(source_lookup[source_id]['target_fields'])}}
                     for row in actions for source_id in row['source_ids']]
                  + [{'id': 'coverage:' + row['source_id'], 'kind': 'coverage', 'proposal': row} for row in coverage])
    if len({row['id'] for row in candidates}) != len(candidates):
        raise ValueError('Action review candidate IDs collide')
    if packet_profile == 'published_l2_facts':
        return {'task': 'review_l1_source_actions', 'purpose': 'main_review',
                '_system_prompt': FACTS_REVIEW_PROMPT, 'contract_version': FACTS_CONTRACT_VERSION,
                'review_contract_version': FACTS_REVIEW_CONTRACT_VERSION, 'packet_contract': FACTS_PACKET_CONTRACT,
                'packet_profile': packet_profile, 'original_source_text_sent': False,
                '_output_schema': review_schema(), 'source_actions': sources, 'candidates': candidates}
    return {'task': 'review_l1_source_actions', 'purpose': 'main_review', '_system_prompt': REVIEW_PROMPT,
            'contract_version': CONTRACT_VERSION,
            'review_contract_version': REVIEW_CONTRACT_VERSION,
            '_output_schema': review_schema(), 'source_actions': sources, 'candidates': candidates}


def _decisions(value, candidates, sources):
    _keys(value, {'decisions'}, 'review')
    if not isinstance(value['decisions'], list):
        raise ValueError('Action review decisions must be an array')
    expected = {row['id']: row for row in candidates}
    source_lookup = {row['source_id']: row for row in sources}
    seen, decisions = set(), []
    for row in value['decisions']:
        _keys(row, {'candidate_id', 'approved', 'reason', 'target_evidence'}, 'review decision')
        identifier = row['candidate_id']
        if not isinstance(identifier, str) or identifier not in expected or identifier in seen:
            raise ValueError('Action review must name every fixed candidate exactly once')
        if type(row['approved']) is not bool:
            raise ValueError('Action review approved must be a true boolean')
        _text(row['reason'], 'review reason')
        evidence = row['target_evidence']
        if not isinstance(evidence, list):
            raise ValueError('Action review target_evidence must be an array')
        candidate = expected[identifier]
        source_ids = ({candidate['proposal']['source_id']} if candidate['kind'] in {'coverage', 'allocation'} else
                      set(candidate['proposal']['source_ids']))
        for locator in evidence:
            _keys(locator, {'source_id', 'field', 'quote'}, 'review target evidence')
            if (not isinstance(locator['source_id'], str) or locator['source_id'] not in source_ids
                    or not isinstance(locator['field'], str)):
                raise ValueError('Action review target evidence must name its assigned source target')
            source = source_lookup[locator['source_id']]
            target = source['target_fields'].get(locator['field'])
            _text(locator['quote'], 'review target quote')
            if not isinstance(target, str) or locator['quote'] not in target:
                raise ValueError('Action review target quote is absent from its exact target_fields definition')
        if candidate['kind'] == 'coverage' and not row['approved'] and not evidence:
            raise ValueError('Rejected action coverage requires exact target_fields evidence')
        if candidate['kind'] == 'allocation' and row['approved'] and not evidence:
            raise ValueError('Approved action allocation requires exact target_fields evidence')
        seen.add(identifier)
        decisions.append(deepcopy(row))
    if seen != set(expected):
        raise ValueError('Action review omitted a fixed frame or source coverage decision')
    return decisions


def _review_partitions(review, limit):
    """Preflight complete candidate dependency closures before any review call.

    An already-fitting request is returned unchanged, preserving journal keys.
    Only oversized requests use partitions. A fixed frame is never divided:
    allocations and coverage carry its full definition and all assigned source
    packets, including evidence from sources other than the candidate's target.
    """
    if len(_json(review)) <= limit:
        return [review]
    actions = {row['proposal']['id']: row['proposal'] for row in review['candidates']
               if row['kind'] == 'action'}

    def packet(candidates):
        frame_ids, source_ids = set(), set()
        for row in candidates:
            proposal = row['proposal']
            if row['kind'] == 'action':
                frame_ids.add(proposal['id'])
            elif row['kind'] == 'allocation':
                frame_ids.add(proposal['action_id'])
                source_ids.add(proposal['source_id'])
            else:
                frame_ids.update(proposal['action_ids'])
                source_ids.add(proposal['source_id'])
        for identifier in frame_ids:
            source_ids.update(actions[identifier]['source_ids'])
        action_candidates = {row['proposal']['id'] for row in candidates if row['kind'] == 'action'}
        return {**review,
                '_system_prompt': review['_system_prompt'] +
                    ' This is a dependency-closed review partition. action_context contains unchanged fixed '
                    'frame definitions needed by these candidates; it is read-only context. Review exactly '
                    'the supplied candidates and return no decisions for context-only frames or sources.',
                'review_scope': 'dependency-closed-candidate-partition-v1',
                'source_actions': [row for row in review['source_actions'] if row['source_id'] in source_ids],
                'action_context': [row for key, row in actions.items()
                                   if key in frame_ids and key not in action_candidates],
                'candidates': candidates}

    partitions, selected = [], []
    for candidate in review['candidates']:
        proposed = packet([*selected, candidate])
        if len(_json(proposed)) > limit:
            if selected:
                partitions.append(packet(selected))
            selected = [candidate]
            if len(_json(packet(selected))) > limit:
                raise ValueError('One complete action review dependency closure exceeds the bounded review request; nothing was truncated')
        else:
            selected.append(candidate)
    if selected:
        partitions.append(packet(selected))
    return partitions


def _action_workers(value):
    if type(value) is not int or not 1 <= value <= 128:
        raise ValueError('action_workers must be an integer from 1 to 128')
    return value


def _prepare_action_batch(batch, main_extraction, main_review, review_limit, packet_profile='source_grounded'):
    """One independent generation/review pipeline; no store or catalog access."""
    payload = _plan_payload(batch, packet_profile)
    proposed = main_extraction.request(deepcopy(payload))
    program_rejections = []
    actions, coverage = _validate(proposed, batch, program_rejections=program_rejections)
    review = _review_payload(batch, actions, coverage, packet_profile)
    partitions = _review_partitions(review, review_limit - 8_000)
    decisions = []
    for partition in partitions:
        reviewed = main_review.request(deepcopy(partition))
        decisions.extend(_decisions(reviewed, partition['candidates'], partition['source_actions']))
    # Check the global candidate set as well as every independently reviewed page.
    decisions = _decisions({'decisions': decisions}, review['candidates'], batch)
    if program_rejections:
        # Keep every sent partition and journal key unchanged.  This metadata
        # exists only in the returned preparation envelope, never model input.
        review = {**review, '_program_rejections': program_rejections}
    return actions, coverage, review, decisions, len(_json(payload)), partitions


def _prepared_action_batches(batches, main_extraction, main_review, review_limit, workers,
                             packet_profile='source_grounded'):
    """Refill every available worker; commit independent batches in order.

    Failure stops dispatch immediately, including failures in a later batch.
    Every started pipeline drains before the exception escapes, so completed
    raw replies remain available in the content-bound model journals.
    """
    from packages.plugins.memory.src.tei_memory.log import event
    from packages.plugins.memory.src.tei_memory.model_dispatch import get_active_dispatch
    dispatch = get_active_dispatch()

    def prepare(item):
        return _prepare_action_batch(item[1], main_extraction, main_review, review_limit, packet_profile)

    def progress(**metrics):
        event('memory.action_scheduler', action_workers=workers, **metrics)

    def stop_dispatch():
        try:
            event('memory.action_dispatch_stopped', reason='preparation_error')
        finally:
            if dispatch is not None:
                dispatch.close()

    for item, result in ordered_spooled_map(enumerate(batches, 1), prepare, workers=workers,
                                           prefix='sennmem-action', progress=progress,
                                           stop_event=Event(),
                                           on_failure=stop_dispatch):
        number, batch = item
        yield number, batch, result


def build_action_index(store, *, catalog, main_extraction=None, main_review=None, action_workers=1,
                       packet_profile='source_grounded'):
    action_workers = _action_workers(action_workers)
    _packet_profile(packet_profile)
    packets = _source_actions_from_catalog(store, catalog)
    if packet_profile == 'published_l2_facts':
        packets = (action_facts(row) for row in packets)
    with JsonSpool(packets, sort_key=lambda row: row['source_id']) as sources:
        return _build_action_index(sources, main_extraction=main_extraction, main_review=main_review,
                                   action_workers=action_workers, packet_profile=packet_profile)


def _build_action_index(sources, *, main_extraction=None, main_review=None, action_workers=1,
                        packet_profile='source_grounded'):
    _packet_profile(packet_profile)
    facts = packet_profile == 'published_l2_facts'
    contract = FACTS_CONTRACT_VERSION if facts else CONTRACT_VERSION
    audit = {'status': 'complete', 'contract_version': contract, 'coverage_scope': COVERAGE_SCOPE,
             'review_contract_version': FACTS_REVIEW_CONTRACT_VERSION if facts else REVIEW_CONTRACT_VERSION,
             'packet_profile': packet_profile, 'original_source_text_sent': not facts,
             'allocation_count': 0, 'approved_allocation_count': 0,
             'model_approved_allocation_count': 0, 'published_allocation_count': 0,
             'published_hardlink_count': 0,
             'model_approved_frame_count': 0, 'published_frame_count': 0,
             'rejected_frame_candidate_ids': [], 'blocked_frame_candidate_ids': [],
             'rejected_allocation_candidate_ids': [], 'blocked_allocation_candidate_ids': [],
             'rejected_coverage_candidate_ids': [], 'rejected_source_action_ids': [],
             'program_rejections': [], 'program_rejection_count': 0, 'model_rejection_count': 0,
             'program_rejected_frame_candidate_ids': [], 'program_blocked_allocation_candidate_ids': [],
             'program_gap_source_action_ids': [], 'program_gap_source_action_count': 0,
             'program_rejection_policy': 'whole-frame-and-all-allocations-on-ungrounded-evidence-v1',
             'incompletely_published_source_action_ids': [],
             'all_source_coverage_approved': True, 'all_proposals_approved': True,
             'semantic_completeness_verified': False, 'semantic_complete': False,
             'publication_rule': 'publish a frame only with an independently approved frame decision and at least one separately approved allocation; coverage rejection records a gap without revoking valid partial allocations',
             'allocation_rule': 'every frame-source allocation must semantically represent its target_fields definition',
             'empty_role_constraint_semantics': 'empty string leaves the role unfilled with no additional restriction; no actor is synthesized',
             'source_action_count': len(sources),
             'source_episode_action_count': sum(row['target_kind'] == 'episode' for row in sources),
             'source_concept_action_count': sum(row['target_kind'] == 'concept' for row in sources),
             'reviewed_source_action_count': 0, 'rejected_source_action_count': 0,
             'generated_action_nodes': 0, 'model_calls': 0, 'extraction_calls': 0, 'review_calls': 0,
             'coverage': [], 'batches': [], 'identity_rule': 'complete normalized semantic frame and description',
             'source_actions_sha256': sources.array_sha256(), 'l2_modified': False}
    if not sources:
        return ActionIndexResult((), (), audit)
    extraction_limit = _backend(main_extraction, 'main_extraction')
    review_limit = _backend(main_review, 'main_review')
    # Leave room for generated fixed proposals and both transport wrappers.
    budget = min(160_000, extraction_limit - 8_000, review_limit - 32_000)
    if budget <= 0:
        raise ValueError('Action model request bound leaves no room for complete source packets')
    nodes, links = {}, {}
    with (_fact_batches(sources, budget, main_extraction) if facts else
          _batches(sources, budget, packet_profile)) as batches:  # preflight before the first call
        if facts:
            audit['batching'] = deepcopy(batches.batching)
        from packages.plugins.memory.src.tei_memory.log import event
        event('memory.action_preflight', source_count=len(sources), batch_count=len(batches),
              logical_model_calls=2 * len(batches), action_workers=action_workers,
              logical_model_calls_kind='minimum; oversized fixed reviews require dependency-closed partitions',
              complete_source_packets=not facts, packet_profile=packet_profile,
              **({'batching': batches.batching} if facts else {}),
              journal_replays_included=True)
        for index, batch, prepared in _prepared_action_batches(
                batches, main_extraction, main_review, review_limit, action_workers, packet_profile):
            actions, coverage, review, decisions, payload_chars, partitions = prepared
            program_rejections = review.get('_program_rejections', [])
            review_payload = {key: value for key, value in review.items() if key != '_program_rejections'}
            program_rejected_ids = {row['raw_action_id'] for row in program_rejections}
            audit['extraction_calls'] += 1
            audit['model_calls'] += 1
            audit['review_calls'] += len(partitions)
            audit['model_calls'] += len(partitions)
            batch_audit = {'index': index, 'source_ids': [row['source_id'] for row in batch],
                                    'extraction_payload_chars': payload_chars,
                                    'review_payload_chars': len(_json(review_payload)),
                                    'review_partitions': [{'candidate_ids': [row['id'] for row in part['candidates']],
                                                           'source_ids': [row['source_id'] for row in part['source_actions']],
                                                           'payload_chars': len(_json(part)),
                                                           'request_sha256': hashlib.sha256(_json(part).encode()).hexdigest()}
                                                          for part in partitions],
                                    'action_proposals': deepcopy(actions), 'coverage_proposals': deepcopy(coverage),
                                    'allocation_proposals': [deepcopy(row) for row in review['candidates']
                                                             if row['kind'] == 'allocation'],
                                    'decisions': decisions, 'published_action_ids': [],
                                    'published_allocation_candidate_ids': [],
                                    'program_rejections': deepcopy(program_rejections),
                                    'program_rejection_count': len(program_rejections),
                                    'model_rejection_count': sum(not row['approved'] for row in decisions)}
            audit['batches'].append(batch_audit)
            decision_map = {row['candidate_id']: row for row in decisions}
            allocation_ids = {row['id'] for row in review['candidates'] if row['kind'] == 'allocation'}
            audit['allocation_count'] += len(allocation_ids)
            audit['approved_allocation_count'] += sum(decision_map[key]['approved'] for key in allocation_ids)
            audit['model_approved_allocation_count'] += sum(decision_map[key]['approved'] for key in allocation_ids)
            qualified = lambda identifier: f'batch:{index}:' + identifier
            for rejection in program_rejections:
                frame_id = qualified('action:' + rejection['raw_action_id'])
                allocations = [qualified('allocation:' + rejection['raw_action_id'] + ':' + source_id)
                               for source_id in rejection['source_ids']]
                audit['program_rejections'].append({**deepcopy(rejection), 'batch': index,
                    'candidate_id': frame_id, 'allocation_candidate_ids': allocations})
                audit['program_rejected_frame_candidate_ids'].append(frame_id)
                audit['program_blocked_allocation_candidate_ids'].extend(allocations)
            if program_rejections:
                audit['all_proposals_approved'] = False
                audit['status'] = 'complete_with_rejections'
                audit['program_rejection_count'] += len(program_rejections)
            for decision in decisions:
                if decision['approved']:
                    continue
                audit['all_proposals_approved'] = False
                audit['status'] = 'complete_with_rejections'
                audit['model_rejection_count'] += 1
                category = ('frame' if decision['candidate_id'].startswith('action:') else
                            'allocation' if decision['candidate_id'].startswith('allocation:') else 'coverage')
                audit[f'rejected_{category}_candidate_ids'].append(qualified(decision['candidate_id']))
            mapping, proposed_mapping, published_sources = {}, {}, {}
            by_id = {row['source_id']: row for row in batch}
            for action in actions:
                definition = {'version': 2, 'contract_version': contract,
                              'frame': action['frame'], 'description': action['description']}
                identifier = _id('frame', definition)
                proposed_mapping[action['id']] = identifier
                frame_approved = decision_map['action:' + action['id']]['approved']
                if frame_approved:
                    audit['model_approved_frame_count'] += 1
                if action['id'] in program_rejected_ids:
                    # Model verdicts are retained exactly.  A positive review
                    # cannot override an invalid mechanical evidence locator.
                    continue
                approved_sources = []
                for source_id in action['source_ids']:
                    allocation_id = 'allocation:' + action['id'] + ':' + source_id
                    if decision_map[allocation_id]['approved']:
                        if frame_approved:
                            approved_sources.append(source_id)
                        else:
                            audit['blocked_allocation_candidate_ids'].append(qualified(allocation_id))
                if not frame_approved:
                    continue
                if not approved_sources:
                    audit['blocked_frame_candidate_ids'].append(qualified('action:' + action['id']))
                    continue
                mapping[action['id']] = identifier
                published_sources[action['id']] = set(approved_sources)
                audit['published_frame_count'] += 1
                batch_audit['published_action_ids'].append(action['id'])
                node = IndexNode(identifier, action['label'], 'action', FRAME_PREFIX + _json(definition),
                                 source=('l1-action:independent-review-approved-published-l2-facts-v1' if facts else
                                         'l1-action:independent-review-approved-v2'))
                # Identical definitions share a conservative identity even when the
                # model used different local IDs or equivalent presentation labels.
                if identifier not in nodes or node.label < nodes[identifier].label:
                    nodes[identifier] = node
                for source_id in approved_sources:
                    source = by_id[source_id]
                    link = HardLink(_id('hardlink', identifier, source['target_kind'], source['target_id']),
                                    identifier, source['target_kind'], source['target_id'])
                    links[(identifier, source['target_kind'], source['target_id'])] = link
                    audit['published_allocation_count'] += 1
                    batch_audit['published_allocation_candidate_ids'].append('allocation:' + action['id'] + ':' + source_id)
            for row in coverage:
                review_decision = decision_map['coverage:' + row['source_id']]
                published = [key for key in row['action_ids']
                             if row['source_id'] in published_sources.get(key, ())]
                complete = review_decision['approved'] and len(published) == len(row['action_ids'])
                program_gap_ids = [key for key in row['action_ids'] if key in program_rejected_ids]
                if program_gap_ids:
                    complete = False
                    audit['all_source_coverage_approved'] = False
                    audit['program_gap_source_action_ids'].append(row['source_id'])
                    audit['program_gap_source_action_count'] += 1
                if not review_decision['approved']:
                    audit['all_source_coverage_approved'] = False
                    audit['rejected_source_action_count'] += 1
                    audit['rejected_source_action_ids'].append(row['source_id'])
                if not complete:
                    audit['incompletely_published_source_action_ids'].append(row['source_id'])
                audit['coverage'].append({**row, 'canonical_action_ids': [mapping[key] for key in published],
                    'proposed_canonical_action_ids': [proposed_mapping[key] for key in row['action_ids']],
                    'unpublished_action_ids': [key for key in row['action_ids'] if key not in published],
                    'publication_complete': complete, 'review': review_decision,
                    'program_gap': bool(program_gap_ids), 'program_gap_action_ids': program_gap_ids})
            audit['reviewed_source_action_count'] += len(coverage)
            rejected = sum(not decision['approved'] for decision in decisions)
            program_rejected = len(program_rejections)
            event('memory.action_batch_committed', level=logging.WARNING if rejected or program_rejected else logging.INFO,
                  batch=index, batch_count=len(batches), committed=index,
                  source_count=len(batch), committed_sources=audit['reviewed_source_action_count'],
                  total_sources=len(sources), model_rejection_count=rejected,
                  program_rejection_count=program_rejected,
                  cumulative_program_rejections=audit['program_rejection_count'],
                  cumulative_rejections=audit['model_rejection_count'] + audit['program_rejection_count'],
                  published_frames=len(batch_audit['published_action_ids']),
                  published_allocations=len(batch_audit['published_allocation_candidate_ids']))
    audit['generated_action_nodes'] = len(nodes)
    audit['published_hardlink_count'] = len(links)
    return ActionIndexResult(tuple(nodes[key] for key in sorted(nodes)),
                             tuple(links[key] for key in sorted(links)), audit)
