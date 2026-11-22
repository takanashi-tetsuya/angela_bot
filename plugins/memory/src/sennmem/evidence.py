"""Explicit, cached model adjudication with program-validated source quotes.

The model owns semantic judgements. The program owns scope, byte-for-byte
field positions and source identity. Conversation messages are never evidence.
"""
from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
from threading import RLock
import time
from weakref import WeakKeyDictionary, WeakValueDictionary

from .contracts import RecallRequest, integer, text
from .model_journal import atomic_json


STATUSES = ('supported', 'insufficient', 'conflict', 'refuted')
ADJUDICATION_PROMPT = (
    'Judge every supplied requirement exactly once using only the supplied Episode source_text. '
    'Conversation and assistant messages only clarify the question; they are not evidence. '
    'Use supported, insufficient, conflict, or refuted. Quote exact nonempty source_text substrings '
    'with Python Unicode character start/end offsets and copy the Episode source_locator exactly. '
    'Supported, refuted, and conflict require source quotations; conflict requires at least two '
    'distinct quotations. Preserve negation, uncertainty, identity distinctions and source speakers. '
    'A navigation candidate or generated summary does not prove an answer. Use insufficient when '
    'the supplied source cannot establish the requirement. Do not invent or repair quotations.'
    ' Report unresolved identity ambiguities and maintenance issues only as observations tied to '
    'supplied Episode IDs and supplied entity IDs; never propose executable graph operations.'
)
REQUIREMENTS_PROMPT = (
    'Return explicit answer requirements for the supplied question using the role-preserving '
    'conversation only to resolve references. Do not invent hidden conditions, answers or evidence. '
    'Each requirement needs a unique ID and text. This is an explicitly requested planning call.'
)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _digest(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _object(properties):
    return {'type': 'object', 'properties': properties, 'required': list(properties),
            'additionalProperties': False}


def _safe_identity(identity):
    forbidden = {'api_key', 'authorization', 'password', 'access_token', 'client_secret', 'headers'}
    def inspect(value):
        if isinstance(value, dict):
            if any(not isinstance(key, str) or key.lower() in forbidden for key in value):
                raise ValueError('Model identity must not contain credentials')
            for child in value.values():
                inspect(child)
        elif isinstance(value, (tuple, list)):
            for child in value:
                inspect(child)
    inspect(identity)
    if not identity or not isinstance(identity, (str, dict)):
        raise ValueError('An explicit nonempty model identity is required')
    _json(identity)
    return deepcopy(identity)


@dataclass(frozen=True)
class EvidenceRequirement:
    id: str
    text: str

    def __post_init__(self):
        text(self.id, 'requirement.id')
        text(self.text, 'requirement.text', maximum=16_384)


@dataclass(frozen=True)
class EvidenceQuote:
    episode_id: str
    field: str
    start: int
    end: int
    text: str
    source_locator: dict


@dataclass(frozen=True)
class RequirementJudgment:
    requirement_id: str
    status: str
    quotes: tuple[EvidenceQuote, ...] = ()
    reason: str = ''
    semantic_source: str = 'model'
    validation_errors: tuple[str, ...] = ()


@dataclass(frozen=True)
class AdjudicationResult:
    status: str
    complete: bool
    requirements: tuple[EvidenceRequirement, ...]
    items: tuple[RequirementJudgment, ...]
    missing_requirements: tuple[str, ...]
    model_identity: object
    cache_key: str
    cache_hit: bool
    round_number: int
    validation_errors: tuple[str, ...] = ()
    semantic_truth_guaranteed: bool = False
    identity_ambiguities: tuple[dict, ...] = ()
    issues: tuple[dict, ...] = ()

    def to_dict(self):
        result = asdict(self)
        result['judgments'] = result['items']
        return result

    @property
    def answer_support(self):
        if self.complete:
            return 'supported'
        return 'partial' if any(row.status != 'insufficient' for row in self.items) else 'insufficient'


def normalize_requirements(values, question):
    """No supplied plan means the original question, without inferred subgoals."""
    if values is None or values == () or values == []:
        return (EvidenceRequirement('question', question),)
    if not isinstance(values, (list, tuple)) or not 1 <= len(values) <= 32:
        raise ValueError('Requirements must contain 1..32 items')
    result = []
    for index, row in enumerate(values):
        if isinstance(row, EvidenceRequirement):
            result.append(row)
        elif isinstance(row, str):
            result.append(EvidenceRequirement(f'r{index + 1}', row))
        elif isinstance(row, dict) and set(row) == {'id', 'text'}:
            result.append(EvidenceRequirement(**row))
        else:
            raise ValueError('A requirement needs exactly id and text')
    if len({row.id for row in result}) != len(result):
        raise ValueError('Requirement IDs must be unique')
    return tuple(result)


def _context(request):
    return {'question': request.question, **request.conversation_context(),
            'user_id': request.user_id, 'session_id': request.session_id,
            'allowed_scopes': list(request.allowed_scopes) if request.allowed_scopes is not None else None}


def _locator(row):
    provenance = row.get('provenance') or {}
    if not isinstance(provenance, dict):
        raise ValueError('Episode provenance must be an object or None')
    source = row.get('source', '')
    if not isinstance(source, str):
        raise ValueError('Episode source must be text')
    locator = {'source': source, 'block': provenance.get('block'),
               'original_id': provenance.get('original_id')}
    if any(value is not None and not isinstance(value, str) for value in locator.values()):
        raise ValueError('Source locator fields must be text or None')
    return locator


def _episodes(request, evidence):
    if not isinstance(evidence, (tuple, list)) or len(evidence) > request.budget.candidate_limit:
        raise ValueError('Evidence exceeds candidate_limit or is not a sequence')
    result = {}
    for original in evidence:
        if not isinstance(original, dict):
            raise ValueError('Evidence must contain Episode objects')
        row = deepcopy(original)
        identifier = text(row.get('episode_id'), 'episode_id', maximum=4096)
        if identifier in result:
            raise ValueError('Evidence Episode IDs must be unique')
        for name in ('source_text', 'summary'):
            if not isinstance(row.get(name, ''), str):
                raise ValueError('Episode text fields must be strings')
        scopes = row.get('scopes', [row['scope']] if 'scope' in row else [])
        if (not isinstance(scopes, (tuple, list)) or any(not isinstance(scope, str) for scope in scopes)
                or len(set(scopes)) != len(scopes)):
            raise ValueError('Evidence scopes must be distinct strings')
        if request.allowed_scopes is not None and not set(scopes).intersection(request.allowed_scopes):
            raise ValueError('Evidence is outside the allowed scopes')
        row['source_locator'] = _locator(row)
        row['scopes'] = list(scopes)
        if not isinstance(row.get('entities', []), (list, tuple)):
            raise ValueError('Episode entities must be a sequence')
        result[identifier] = row
    _json(result)
    return result


def _schema(requirements):
    nullable_text = {'type': ['string', 'null']}
    locator = _object({'source': {'type': 'string'}, 'block': nullable_text, 'original_id': nullable_text})
    quote = _object({'episode_id': {'type': 'string'}, 'field': {'type': 'string', 'enum': ['source_text']},
                     'start': {'type': 'integer', 'minimum': 0}, 'end': {'type': 'integer', 'minimum': 1},
                     'text': {'type': 'string'}, 'source_locator': locator})
    item = _object({'requirement_id': {'type': 'string', 'enum': [row.id for row in requirements]},
                    'status': {'type': 'string', 'enum': list(STATUSES)},
                    'quotes': {'type': 'array', 'maxItems': 64, 'items': quote}, 'reason': {'type': 'string'}})
    ids = {'type': 'array', 'maxItems': 64, 'items': {'type': 'string'}}
    ambiguity = _object({'group_id': {'type': 'string'}, 'episode_ids': ids, 'entity_ids': ids,
                         'reason': {'type': 'string'}})
    issue = _object({'kind': {'type': 'string', 'enum': ['identity_ambiguity', 'evidence_conflict', 'other']},
                     'episode_ids': ids, 'reason': {'type': 'string'}})
    return _object({'items': {'type': 'array', 'minItems': len(requirements),
                             'maxItems': len(requirements), 'items': item},
                    'identity_ambiguities': {'type': 'array', 'maxItems': 32, 'items': ambiguity},
                    'issues': {'type': 'array', 'maxItems': 32, 'items': issue}})


class EvidenceAdjudicator:
    """No implicit planner call, semantic retry, quote repair or memory writes.

    Application callers supply RequestExecution for shared deadlines and quotas.
    The direct adapter API also bounds call/character counts; the explicit model
    backend remains responsible for interrupting a blocking transport timeout.
    """
    def __init__(self, model, *, model_identity, planner=None, planner_identity=None,
                 cache=None, cache_entries=64):
        if not callable(getattr(model, 'request', None)):
            raise ValueError('An explicit model.request backend is required')
        integer(cache_entries, 'cache_entries', 1, 1024)
        self.model, self.model_identity = model, _safe_identity(model_identity)
        if planner is None:
            if planner_identity is not None:
                raise ValueError('planner_identity requires an explicit planner backend')
            # Direct legacy users retain their explicitly supplied one-model
            # adapter. Configured runtime always passes independent purposes.
            self.planner, self.planner_identity = model, deepcopy(self.model_identity)
        else:
            if not callable(getattr(planner, 'request', None)):
                raise ValueError('An explicit planner.request backend is required')
            self.planner, self.planner_identity = planner, _safe_identity(planner_identity)
        self.cache = Path(cache).resolve() if cache is not None else None
        if self.cache is not None:
            self.cache.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.cache.chmod(0o700)
        self.cache_entries = cache_entries
        self._cache, self._locks = OrderedDict(), WeakValueDictionary()
        self._states, self._guard = WeakKeyDictionary(), RLock()
        self.calls = self.cache_hits = 0

    def capabilities(self):
        return {'requirement_adjudication': True, 'explicit_requirement_planning': True,
                'source_quote_validation': 'exact_episode_source_text_v1',
                'semantic_judgment': 'model', 'semantic_truth_guaranteed': False,
                'requirement_planning_purpose': getattr(self.planner, 'purpose', 'explicit_backend'),
                'evidence_adjudication_purpose': getattr(self.model, 'purpose', 'explicit_backend'),
                'visible_context_used_as_evidence': False, 'adjudication_round_limit': 2}

    @contextmanager
    def _key_lock(self, key, request, execution):
        with self._guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = RLock()
                self._locks[key] = lock
        while not lock.acquire(timeout=0.05):
            self._checkpoint(request, execution)
        try:
            self._checkpoint(request, execution)
            if self.cache is None:
                yield
            else:
                with (self.cache / (key + '.lock')).open('a+b') as stream:
                    os.fchmod(stream.fileno(), 0o600)
                    while True:
                        self._checkpoint(request, execution)
                        try:
                            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            break
                        except BlockingIOError:
                            time.sleep(0.01)
                    yield
        finally:
            lock.release()

    def _state(self, request):
        return self._states.setdefault(request, {'started': time.monotonic(), 'calls': 0,
            'input_characters': 0, 'output_characters': 0, 'round_keys': []})

    def _checkpoint(self, request, execution):
        callback = getattr(execution, 'checkpoint', None)
        if callable(callback):
            callback()
        with self._guard:
            if time.monotonic() - self._state(request)['started'] >= request.budget.time_seconds:
                raise ValueError('Adjudication time budget exhausted')

    def _raw(self, request, payload, binding, execution, purpose, *, model=None, model_identity=None):
        backend = self.model if model is None else model
        identity = self.model_identity if model_identity is None else model_identity
        key = _digest({'contract': 'evidence-adjudication-v1', 'model': identity,
                       'payload': payload, 'binding': binding})
        with self._key_lock(key, request, execution):
            with self._guard:
                raw = self._cache.get(key)
                if raw is not None:
                    self._cache.move_to_end(key)
                    self.cache_hits += 1
                    return deepcopy(raw['raw']), key, True
            path = self.cache / (key + '.json') if self.cache is not None else None
            if path is not None and path.exists():
                receipt = json.loads(path.read_bytes())
                if (set(receipt) != {'version', 'key', 'raw', 'raw_sha256'}
                        or receipt['version'] != 1 or receipt['key'] != key
                        or receipt['raw_sha256'] != _digest(receipt['raw'])):
                    raise ValueError('Adjudication cache integrity or binding mismatch')
                raw, hit = receipt['raw'], True
            else:
                if len(_json(payload)) > request.budget.input_characters:
                    raise ValueError('Adjudication input character budget exhausted; nothing was truncated')
                with self._guard:
                    state = self._state(request)
                    if execution is None and (state['calls'] >= request.budget.model_calls
                            or state['input_characters'] + len(_json(payload)) > request.budget.input_characters):
                        raise ValueError('Adjudication call or input character budget exhausted')
                    state['calls'] += 1
                    state['input_characters'] += len(_json(payload))
                    self.calls += 1
                raw = (execution.call_model(backend, deepcopy(payload),
                                            purpose=getattr(backend, 'purpose', purpose))
                       if execution is not None else backend.request(deepcopy(payload)))
                _json(raw)
                hit = False
                if path is not None:
                    atomic_json(path, {'version': 1, 'key': key, 'raw': raw, 'raw_sha256': _digest(raw)})
            with self._guard:
                if not hit:
                    self._state(request)['output_characters'] += len(_json(raw))
                self._cache[key] = {'raw': deepcopy(raw)}
                self._cache.move_to_end(key)
                while len(self._cache) > self.cache_entries:
                    self._cache.popitem(last=False)
                self.cache_hits += int(hit)
            self._checkpoint(request, execution)
            if not hit and execution is None and self._state(request)['output_characters'] > request.budget.output_characters:
                raise ValueError('Adjudication output character budget exhausted')
            return deepcopy(raw), key, hit

    def requirements(self, request, *, snapshot_version, navigation_version, execution=None):
        """An explicitly invoked optional planning call; recall never invokes it implicitly."""
        if not isinstance(request, RecallRequest):
            raise ValueError('requirements requires RecallRequest')
        self._checkpoint(request, execution)
        text(snapshot_version, 'snapshot_version', maximum=4096)
        text(navigation_version, 'navigation_version', maximum=4096)
        schema = _object({'requirements': {'type': 'array', 'minItems': 1, 'maxItems': 32,
            'items': _object({'id': {'type': 'string'}, 'text': {'type': 'string'}})}})
        payload = {'task': 'plan_recall_requirements', **_context(request),
                   'snapshot_version': snapshot_version, 'navigation_version': navigation_version,
                   '_system_prompt': REQUIREMENTS_PROMPT, '_output_schema': schema}
        raw, _, _ = self._raw(request, payload, {}, execution, 'requirements',
                             model=self.planner, model_identity=self.planner_identity)
        if not isinstance(raw, dict) or set(raw) != {'requirements'} or not raw['requirements']:
            raise ValueError('Explicit requirement planning returned an invalid response')
        return normalize_requirements(raw['requirements'], request.question)

    def adjudicate(self, request, evidence, requirements=None, *, snapshot_version,
                   navigation_version, association_revision=0, round_number=1, execution=None):
        if not isinstance(request, RecallRequest):
            raise ValueError('adjudicate requires RecallRequest')
        self._checkpoint(request, execution)
        integer(round_number, 'round_number', 1, request.budget.adjudication_rounds)
        text(snapshot_version, 'snapshot_version', maximum=4096)
        text(navigation_version, 'navigation_version', maximum=4096)
        integer(association_revision, 'association_revision', 0, 2**63 - 1)
        requirements = normalize_requirements(requirements, request.question)
        episodes = _episodes(request, evidence)
        binding = {'context': _context(request), 'snapshot_version': snapshot_version,
                   'navigation_version': navigation_version,
                   'association_revision': association_revision,
                   'requirements': [asdict(row) for row in requirements]}
        payload = {'task': 'adjudicate_recall_evidence', **binding,
                   'evidence': list(episodes.values()), '_system_prompt': ADJUDICATION_PROMPT,
                   '_output_schema': _schema(requirements)}
        semantic_key = _digest({'binding': binding, 'evidence': episodes,
                                'model': self.model_identity, 'prompt': ADJUDICATION_PROMPT})
        with self._guard:
            state = self._state(request)
            if state.get('binding', binding) != binding:
                raise ValueError('A request cannot change context, versions or requirements between rounds')
            state['binding'] = binding
            if semantic_key not in state['round_keys']:
                if round_number != len(state['round_keys']) + 1 or len(state['round_keys']) >= request.budget.adjudication_rounds:
                    raise ValueError('Adjudication round limit or sequence exceeded')
                state['round_keys'].append(semantic_key)
        if not episodes:
            items = tuple(RequirementJudgment(row.id, 'insufficient', reason='No Episode source evidence supplied.',
                                              semantic_source='program_absence') for row in requirements)
            return self._result(requirements, items, semantic_key, False, round_number)
        raw, cache_key, cache_hit = self._raw(request, payload, binding, execution, 'evidence_adjudication')
        items, errors = self._validate(raw, requirements, episodes)
        ambiguities, issues, observation_errors = self._observations(raw, episodes)
        return self._result(requirements, items, cache_key, cache_hit, round_number,
                            (*errors, *observation_errors), ambiguities, issues)

    def _result(self, requirements, items, key, hit, round_number, errors=(), ambiguities=(), issues=()):
        complete = not errors and all(row.status == 'supported' for row in items)
        partial = any(row.status != 'insufficient' for row in items)
        return AdjudicationResult('invalid_response' if errors else 'supported' if complete else 'partial' if partial else 'insufficient',
            complete, requirements, tuple(items), tuple(row.text for row in requirements
                if next(item for item in items if item.requirement_id == row.id).status != 'supported'),
            deepcopy(self.model_identity), key, hit, round_number, tuple(errors), False,
            tuple(ambiguities), tuple(issues))

    @staticmethod
    def _observations(raw, episodes):
        ambiguities, issues, errors = [], [], []
        if not isinstance(raw, dict):
            return (), (), ()
        for name, accepted in [('identity_ambiguities', ambiguities), ('issues', issues)]:
            rows = raw.get(name, [])
            if not isinstance(rows, list) or len(rows) > 32:
                errors.append(f'{name}: observations must be a bounded array')
                continue
            for row in rows:
                try:
                    fields = ({'group_id', 'episode_ids', 'entity_ids', 'reason'} if name == 'identity_ambiguities'
                              else {'kind', 'episode_ids', 'reason'})
                    if not isinstance(row, dict) or set(row) != fields:
                        raise ValueError('Observation has invalid fields; executable instructions are forbidden')
                    text(row['reason'], 'observation.reason', maximum=16_384)
                    ids = row['episode_ids']
                    if (not isinstance(ids, list) or not ids or len(ids) > 64
                            or any(not isinstance(value, str) for value in ids)
                            or len(set(ids)) != len(ids) or set(ids) - episodes.keys()):
                        raise ValueError('Observation must reference supplied Episode IDs')
                    if name == 'identity_ambiguities':
                        text(row['group_id'], 'observation.group_id')
                        references = row['entity_ids']
                        entities = {entity['id'] for identifier in ids
                                    for entity in episodes[identifier].get('entities', [])
                                    if isinstance(entity, dict) and isinstance(entity.get('id'), str)}
                        if (not isinstance(references, list) or len(references) > 64
                                or any(not isinstance(value, str) for value in references)
                                or len(set(references)) != len(references) or set(references) - entities):
                            raise ValueError('Identity observation must reference supplied entity IDs')
                    elif row['kind'] not in ('identity_ambiguity', 'evidence_conflict', 'other'):
                        raise ValueError('Unknown observation kind')
                    accepted.append(deepcopy(row))
                except (ValueError, TypeError) as error:
                    errors.append(f'{name}: {error}')
        return tuple(ambiguities), tuple(issues), tuple(errors)

    @staticmethod
    def _validate(raw, requirements, episodes):
        identifiers = {row.id for row in requirements}
        if (not isinstance(raw, dict) or set(raw) - {'items', 'identity_ambiguities', 'issues'} or 'items' not in raw
                or not isinstance(raw['items'], list)
                or any(not isinstance(row, dict) for row in raw['items'])
                or len(raw['items']) != len(requirements)
                or any(not isinstance(row.get('requirement_id'), str) for row in raw['items'])
                or {row.get('requirement_id') for row in raw['items']} != identifiers):
            error = 'Adjudication must decide each requirement exactly once'
            return tuple(RequirementJudgment(row.id, 'insufficient', reason=error,
                semantic_source='invalid_model_output', validation_errors=(error,)) for row in requirements), (error,)
        results, errors = [], []
        by_id = {row['requirement_id']: row for row in raw['items']}
        for requirement in requirements:
            row, failures, quotes = by_id[requirement.id], [], []
            if set(row) != {'requirement_id', 'status', 'quotes', 'reason'} or row.get('status') not in STATUSES:
                failures.append('Invalid requirement decision fields or status')
            if not isinstance(row.get('reason'), str) or not row['reason'].strip():
                failures.append('A model decision needs a reason')
            if not isinstance(row.get('quotes'), list) or len(row.get('quotes', [])) > 64:
                failures.append('Quotes must be a bounded array')
            else:
                for quote in row['quotes']:
                    try:
                        if not isinstance(quote, dict) or set(quote) != {'episode_id', 'field', 'start', 'end', 'text', 'source_locator'}:
                            raise ValueError('A quote needs exact source locator fields')
                        episode = episodes.get(quote['episode_id'])
                        if episode is None or quote['field'] != 'source_text':
                            raise ValueError('A quote must cite supplied Episode source_text')
                        source = episode.get('source_text', '')
                        if (not episode['source_locator']['source'].strip()
                                or quote['source_locator'] != episode['source_locator']):
                            raise ValueError('A quote source locator is missing or differs from the Episode')
                        if (type(quote['start']) is not int or type(quote['end']) is not int
                                or not 0 <= quote['start'] < quote['end'] <= len(source)
                                or not isinstance(quote['text'], str) or not quote['text'].strip()
                                or source[quote['start']:quote['end']] != quote['text']):
                            raise ValueError('Quote positions and text must match the original field exactly')
                        quotes.append(EvidenceQuote(**deepcopy(quote)))
                    except (ValueError, TypeError) as error:
                        failures.append(str(error))
            status = row.get('status')
            if status in ('supported', 'refuted', 'conflict') and not quotes:
                failures.append('A non-insufficient judgement requires source quotations')
            if status == 'conflict' and len({(q.episode_id, q.start, q.end) for q in quotes}) < 2:
                failures.append('Conflict requires at least two distinct source quotations')
            if failures:
                errors.extend(f'{requirement.id}: {error}' for error in failures)
                results.append(RequirementJudgment(requirement.id, 'insufficient', reason='Model output failed source validation.',
                    semantic_source='invalid_model_output', validation_errors=tuple(failures)))
            else:
                results.append(RequirementJudgment(requirement.id, status, tuple(quotes), row['reason']))
        return tuple(results), tuple(errors)
