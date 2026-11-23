"""Independent, source-bound extraction tasks and deterministic NLI claims."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path

from .codex_cli import _validate
from .natural_source import narrative_view, verify_source_snapshot
from .primary_source import PRIMARY_SOURCE_PROFILE, evidence_schema, selected_languages
from .proposal_ops import _evidence, alias_evidence

_COLLECTIONS = {'episode': 'episodes', 'concept': 'concepts', 'association': 'associations'}
_KINDS = {'person': '人物', 'organization': '組織', 'object': '物', 'place': '場所',
          'action': '行動', 'topic': '話題'}
_SCHEMA = Path(__file__).resolve().parents[2] / 'configs/tei_memory.schema_v6.json'


def _collection(task):
    if task not in _COLLECTIONS:
        raise ValueError(f'Unknown extraction task: {task!r}')
    return _COLLECTIONS[task]


def item_id(task, item) -> str:
    """Return the rewrite target key; associations never acquire a local ID."""
    _collection(task)
    if task == 'association':
        return json.dumps([item['episode_id'], item['concept_id']], ensure_ascii=False, separators=(',', ':'))
    return item['id']


def _map(task, items):
    result = {}
    for item in items:
        key = item_id(task, item)
        if not isinstance(key, str) or not key.strip() or key in result:
            raise ValueError(f'Duplicate or blank {task} ID: {key!r}')
        result[key] = item
    return result


def _targets(task, payload, ids):
    if ids is None:
        return None
    if isinstance(ids, (str, bytes)):
        raise ValueError('Rewrite IDs must be a collection of IDs')
    targets = list(ids)
    if any(not isinstance(key, str) or not key.strip() for key in targets) or len(set(targets)) != len(targets):
        raise ValueError('Rewrite IDs must be distinct nonblank strings')
    previous = _map(task, (payload or {}).get(_collection(task), []))
    if set(targets) - previous.keys():
        raise ValueError('Unknown rewrite target IDs')
    return {key: previous[key] for key in sorted(targets)}


def _object(properties):
    return dict(type='object', additionalProperties=False, properties=properties, required=list(properties))


def _evidence_schema(indices):
    return dict(type='array', minItems=1, items=_object({
        'record': dict(type='integer', enum=indices), 'language': dict(type='string', const='ja')}))


def task_schema(task, document, payload=None, ids=None, *, narrative_profile=None) -> dict:
    """Build a strict single-task envelope; validators enforce exact ID coverage."""
    if narrative_profile not in (None, PRIMARY_SOURCE_PROFILE):
        raise ValueError("Unknown task narrative profile")
    preferred = narrative_profile == PRIMARY_SOURCE_PROFILE
    collection = _collection(task)
    targets = _targets(task, payload, ids)
    indices = [row['index'] for row in document['records']]
    japanese = [row['index'] for row in document['records'] if 'ja' in row['languages']]
    if preferred:
        japanese = list(selected_languages(document))

    def bound_evidence(indices):
        return evidence_schema(document, indices) if preferred else _evidence_schema(indices)

    base = json.loads(_SCHEMA.read_text())['properties']
    if task in ('episode', 'concept'):
        item = deepcopy(base['stages' if task == 'episode' else 'concepts']['items'])
        if task == 'episode':
            for field in ('start_record', 'end_record'):
                item['properties'][field]['enum'] = indices
            item['properties']['version_notes']['maxItems'] = 0
        else:
            item['properties']['evidence'] = bound_evidence(japanese)
            source_label = 'source' if preferred else 'Japanese'
            item['properties']['aliases']['description'] = (
                f'Exact literal spellings in cited {source_label} bodies or speaker labels; invalid aliases are rejected.')
        if targets is not None:
            variants = []
            for key, original in targets.items():
                variant = deepcopy(item)
                variant['properties']['id']['const'] = key
                if task == 'episode':
                    for field in ('start_record', 'end_record'):
                        variant['properties'][field]['const'] = original[field]
                variants.append(variant)
            item = {'anyOf': variants} if variants else False
    else:
        episodes = _map('episode', (payload or {}).get('episodes', []))
        concepts = _map('concept', (payload or {}).get('concepts', []))
        variants = []
        for episode_id, episode in episodes.items():
            allowed = [i for i in japanese if episode['start_record'] <= i <= episode['end_record']]
            target_concepts = list(concepts) if targets is None else [
                row['concept_id'] for row in targets.values() if row['episode_id'] == episode_id]
            if target_concepts:
                variants.append(_object({
                    'episode_id': dict(type='string', const=episode_id),
                    'concept_id': dict(type='string', enum=target_concepts),
                    'evidence': bound_evidence(allowed)}))
        item = {'anyOf': variants} if variants else False
    array = dict(type='array', items=item, minItems=1 if task == 'episode' and targets is None else 0)
    if targets is not None:
        array.update(minItems=len(targets), maxItems=len(targets))
    return _object({collection: array})


def validate_task(task, reply, document, payload=None, ids=None, *, check_alias_evidence=True, narrative_profile=None) -> None:
    """Check structure and original bindings without repairing or judging prose."""
    collection = _collection(task)
    verify_source_snapshot(document)
    schema = task_schema(task, document, payload, ids, narrative_profile=narrative_profile)
    _validate(reply, schema, schema)
    items = reply[collection]
    actual = _map(task, items)
    targets = _targets(task, payload, ids)
    if targets is not None and actual.keys() != targets.keys():
        raise ValueError('Rewrite must cover exactly the target IDs')
    indices = [row['index'] for row in document['records']]
    if len(indices) != len(set(indices)):
        raise ValueError('Duplicate source record indices')
    covered = []
    for offset, item in enumerate(items):
        if any(isinstance(value, str) and not value.strip() for value in item.values()):
            raise ValueError('Task fields must not be blank')
        if task == 'episode':
            first, last = item['start_record'], item['end_record']
            if first > last:
                raise ValueError('Invalid episode boundaries')
            covered.extend(index for index in indices if first <= index <= last)
        else:
            _evidence(item['evidence'], document, f'$.{collection}[{offset}].evidence')
            if task == 'concept':
                if len(set(item['aliases'])) != len(item['aliases']):
                    raise ValueError('Duplicate aliases')
                for alias in item['aliases']:
                    if not alias.strip() or (check_alias_evidence and not alias_evidence(item, alias, document)):
                        raise ValueError('Alias must be literal in cited source' if narrative_profile == PRIMARY_SOURCE_PROFILE
                                         else 'Alias must be literal in cited Japanese source')
    if task == 'episode' and targets is None and covered != indices:
        raise ValueError('Episodes must cover every source record exactly once in order')


def _premise(document, indices):
    # The renderer preserves choice/branch modality, unlike a body-only join.
    text = narrative_view(document, 'ja', record_indices=indices, include_external_options=False)
    absent = [str(row['index']) for row in document['records']
              if row['index'] in indices and not row.get('speakers', {}).get('ja')]
    if absent:
        text += '\n來源狀態（非台詞）：Record ' + '、'.join(absent) + ' 沒有明示日文說話者；不得推定說話者。'
    return text


def review_units(payload, document) -> list[dict]:
    """Emit traceable claims, never using generated titles/descriptions as premises."""
    for task, collection in _COLLECTIONS.items():
        validate_task(task, {collection: payload[collection]}, document, payload)
    units = []
    premises = {}

    def add(task, item, field, indices, hypothesis):
        key = item_id(task, item)
        # JSON tuple encoding avoids collisions from punctuation in model IDs.
        pair_id = json.dumps([task, key, field], ensure_ascii=False, separators=(',', ':'))
        scope = tuple(indices)
        if scope not in premises:
            premises[scope] = _premise(document, indices)
        units.append(dict(pair_id=pair_id, task=task, item_id=key, field=field,
                          records=list(indices), source_language='ja',
                          premise=premises[scope], hypothesis=hypothesis))

    episodes = _map('episode', payload['episodes'])
    concepts = _map('concept', payload['concepts'])
    for episode in episodes.values():
        selected = [row['index'] for row in document['records']
                    if episode['start_record'] <= row['index'] <= episode['end_record']]
        for field in ('title', 'action', 'summary'):
            add('episode', episode, field, selected, episode[field])
    for concept in concepts.values():
        selected = sorted({row['record'] for row in concept['evidence']})
        name = concept['name']
        add('concept', concept, 'name', selected, f'この場面では「{name}」に言及している。')
        add('concept', concept, 'kind', selected, f'「{name}」は{_KINDS[concept["kind"]]}である。')
        add('concept', concept, 'description', selected, f'「{name}」について：{concept["description"]}')
        for offset, alias in enumerate(concept['aliases']):
            bound = sorted({ref['record_index'] for ref in alias_evidence(concept, alias, document)})
            add('concept', concept, f'aliases[{offset}]', bound, f'「{alias}」は「{name}」を指す。')
        for index in selected:
            add('concept', concept, f'occurrence:{index}:ja', [index], f'この場面では「{name}」に言及している。')
    for association in payload['associations']:
        concept = concepts[association['concept_id']]
        selected = sorted({row['record'] for row in association['evidence']})
        claim = f'この場面では「{concept["name"]}」に言及している。'
        add('association', association, 'participation', selected, claim)
        for index in selected:
            add('association', association, f'occurrence:{index}:ja', [index], claim)
    return units
