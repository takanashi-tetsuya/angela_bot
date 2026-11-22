"""Independent reviewed Association additions and tombstones over immutable L2.

An answer is a work trigger, never the proof of a Concept/Episode membership.
This sidecar does not contain L1 proposals and cannot edit either endpoint.
"""
from __future__ import annotations

from contextlib import closing
from copy import deepcopy
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import sqlite3
from types import MappingProxyType

from .types import Association
from .bootstrap_windows import check_model_request, partition_source_pack, window_metadata
from .token_budget import TokenBudgetError


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _digest(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _text(value, name):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{name} must be nonempty text')


def _scopes(value):
    if value is None:
        return None
    if (not isinstance(value, (list, tuple, set, frozenset))
            or any(not isinstance(item, str) or (item != '' and not item.strip()) for item in value)
            or len(value) != len(set(value))):
        raise ValueError('Association scopes must be unique strings; blank scope names are invalid')
    return tuple(sorted(value))


def _scoped_base(base, scopes):
    if scopes is None:
        return base
    actual = getattr(base, 'scopes', None)
    if actual is not None:
        if not set(actual) <= set(scopes):
            raise ValueError('Association source view exceeds the authorized scopes')
        return base
    from .scope import ScopedStore
    path = getattr(base, 'path', None)
    catalog = None if path is None or str(path) == ':memory:' else Path(path).parent / 'catalog.sqlite'
    if catalog is not None and catalog.is_file():
        with closing(sqlite3.connect(catalog.resolve().as_uri() + '?mode=ro', uri=True)) as db:
            view = ScopedStore(base, scopes, catalog=db, provenance_base=base)
    else:
        view = ScopedStore(base, scopes, provenance_base=base)
    view.source_guard = getattr(base, 'source_guard', None)
    return view


class AssociationSnapshot:
    """One pinned overlay; subsequent publications cannot change this view."""

    def __init__(self, base, *, revision, base_version, document, content_digest,
                 repository_id, allowed_scopes=None, reserved_ids=()):
        self._base = base
        self.revision = revision
        self.base_version = base_version
        self.content_digest = content_digest
        self.repository_id = repository_id
        self.allowed_scopes = _scopes(allowed_scopes)
        self._document = deepcopy(document)
        self._reserved_ids = frozenset(reserved_ids) | frozenset(
            row['id'] for row in document['additions']) | frozenset(document['tombstones'])
        visible_concepts = {row.id for row in base.concepts()}
        visible_episodes = {row.id for row in base.episodes()}
        removed = frozenset(document['tombstones'])
        records = {row.id: row for row in base.associations() if row.id not in removed}
        for raw in document['additions']:
            row = Association(**raw)
            if row.id in records:
                raise ValueError('Association overlay replaces an existing identity')
            if row.concept_id in visible_concepts and row.episode_id in visible_episodes:
                records[row.id] = row
        self._associations = MappingProxyType(dict(sorted(records.items())))
        self.graph_version = ('association-overlay-v1', base_version, repository_id,
                              revision, content_digest, self.allowed_scopes)

    def associations(self):
        return tuple(self._associations.values())

    def get_association(self, identifier):
        return self._associations[identifier]

    @property
    def diffusion_graph(self):
        from .graph_cache import get_graph
        return get_graph(self, self.graph_version)

    def overlay_document(self):
        return deepcopy(self._document)

    def export_document(self):
        return {'format_version': 1, **{table: [asdict(row) for row in getattr(self, table)()]
                for table in ('index_nodes', 'exploration_edges', 'hardlinks',
                              'concepts', 'episodes', 'associations')}}

    def statistics(self):
        return {table: len(getattr(self, table)()) for table in
                ('index_nodes', 'exploration_edges', 'hardlinks', 'concepts', 'episodes', 'associations')}

    def __getattr__(self, name):
        if (name.startswith('_') or name.startswith(('put_', 'delete_', 'remove_'))
                or name in {'import_document', 'close', 'transaction'}):
            raise AttributeError('An Association snapshot is read-only')
        return getattr(self._base, name)


_SCHEMA = {'association_versions': {'revision', 'base_version', 'document', 'digest',
                                   'event_id', 'operations', 'reviews', 'source_pack'}}


class AssociationRepository:
    def __init__(self, path):
        from .sidecar import validate_existing_sidecar, stamp_sidecar
        self.path = Path(path)
        validate_existing_sidecar(self.path, _SCHEMA)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('''CREATE TABLE IF NOT EXISTS association_versions(
                revision INTEGER PRIMARY KEY, base_version TEXT NOT NULL,
                document TEXT NOT NULL, digest TEXT NOT NULL, event_id TEXT UNIQUE,
                operations TEXT, reviews TEXT, source_pack TEXT)''')
        self.path.chmod(0o600)
        stamp_sidecar(self.path, _SCHEMA)

    def snapshot(self, base_store, *, base_version, allowed_scopes=None, source_locator=None, revision=None):
        _text(base_version, 'base_version')
        if revision is not None and (type(revision) is not int or revision < 0):
            raise ValueError('Association revision must be a nonnegative integer')
        if str(getattr(base_store, 'path', ':memory:')) != ':memory:':
            if Path(base_store.path).resolve() == self.path.resolve():
                raise ValueError('Association sidecar must differ from the published memory')
        query = ('SELECT revision,base_version,document,digest FROM association_versions '
                 + ('ORDER BY revision DESC LIMIT 1' if revision is None else 'WHERE revision=?'))
        parameters = () if revision is None else (revision,)
        with closing(sqlite3.connect(self.path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
            row = db.execute(query, parameters).fetchone()
        if row is None:
            if revision not in (None, 0):
                raise ValueError('Captured Association revision is unavailable')
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute('BEGIN IMMEDIATE')
                row = db.execute(query, parameters).fetchone()
                if row is None:
                    if db.execute('SELECT 1 FROM association_versions LIMIT 1').fetchone() is not None:
                        raise ValueError('Captured Association revision is unavailable')
                    document = {'additions': [], 'tombstones': []}
                    row = (0, base_version, _json(document), _digest(document))
                    db.execute('INSERT INTO association_versions VALUES(?,?,?,?,NULL,NULL,NULL,NULL)', row)
        if row[1] != base_version:
            raise ValueError('Association sidecar belongs to a different immutable release')
        document = json.loads(row[2])
        if set(document) != {'additions', 'tombstones'} or _digest(document) != row[3]:
            raise ValueError('Association overlay digest or document mismatch')
        scopes = _scopes(allowed_scopes)
        snapshot = AssociationSnapshot(_scoped_base(base_store, scopes), revision=row[0],
            base_version=base_version, document=document, content_digest=row[3],
            repository_id=str(self.path.resolve()), allowed_scopes=scopes,
            reserved_ids=(item.id for item in base_store.associations()))
        snapshot.source_locator = source_locator
        return snapshot

    def matches_publication(self, event_id, *, base_version, operations=None, reviews=None, source_pack=None):
        with closing(sqlite3.connect(self.path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
            row = db.execute('SELECT revision,base_version,document,digest,operations,reviews,source_pack '
                             'FROM association_versions WHERE event_id=?', (event_id,)).fetchone()
        if (row is None or row[1] != base_version or _digest(json.loads(row[2])) != row[3]
                or (operations is not None and row[4] != _json(operations))
                or (reviews is not None and row[5] != _json(reviews))
                or (source_pack is not None and row[6] != _json(source_pack))):
            return None
        return row[0]

    def publish(self, snapshot, operations, reviews, *, source_pack, event_id, cancel_check=None,
                operation_windows=None):
        """Publish approved independent items; normal rejection retains the others."""
        _text(event_id, 'event_id')
        if snapshot.repository_id != str(self.path.resolve()):
            raise ValueError('Association snapshot belongs to another repository')
        if cancel_check is not None:
            cancel_check()
        validate_source_pack(snapshot, source_pack)
        maximum = _window_operation_limit(operations, operation_windows)
        approved = _reviewed_operations(snapshot, operations, reviews, source_pack, max_operations=maximum)
        if not approved:
            return snapshot.revision
        document = snapshot.overlay_document()
        additions = {row['id']: row for row in document['additions']}
        tombstones = set(document['tombstones'])
        for operation in approved:
            identifier = operation['association_id']
            if operation['operation'] == 'add':
                additions[identifier] = deepcopy(operation['association'])
            else:
                additions.pop(identifier, None)
                tombstones.add(identifier)
        document = {'additions': [additions[key] for key in sorted(additions)],
                    'tombstones': sorted(tombstones)}
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            existing = db.execute('SELECT revision,base_version,operations,reviews,source_pack '
                                  'FROM association_versions WHERE event_id=?', (event_id,)).fetchone()
            if existing is not None:
                if existing[1:] != (snapshot.base_version, _json(operations), _json(reviews), _json(source_pack)):
                    raise ValueError('Association event already published with different reviewed contents')
                return existing[0]
            head = db.execute('SELECT revision,base_version,digest FROM association_versions '
                              'ORDER BY revision DESC LIMIT 1').fetchone()
            if head != (snapshot.revision, snapshot.base_version, snapshot.content_digest):
                raise ValueError('Association revision changed; fresh proposal and review are required')
            validate_source_pack(snapshot, source_pack)
            if cancel_check is not None:
                cancel_check()
            revision = snapshot.revision + 1
            db.execute('INSERT INTO association_versions VALUES(?,?,?,?,?,?,?,?)',
                (revision, snapshot.base_version, _json(document), _digest(document), event_id,
                 _json(operations), _json(reviews), _json(source_pack)))
            from .execution import get_current_execution
            execution = get_current_execution()
            if execution is not None:
                with execution.lock:
                    execution.checkpoint()
                    if cancel_check is not None:
                        cancel_check()
                    db.commit()
            elif cancel_check is not None:
                cancel_check()
        return revision


def _record(snapshot, kind, identifier):
    if kind == 'concept':
        return snapshot.get_concept(identifier)
    if kind == 'episode':
        return snapshot.get_episode(identifier)
    if kind == 'association':
        return snapshot.get_association(identifier)
    raise ValueError('Association proof must reference only Concept, Episode or Association records')


def _locator(snapshot, kind, record):
    from .answer_growth import compact_locator
    resolver = getattr(snapshot, 'source_locator', None)
    if resolver is not None:
        result = resolver(snapshot, kind + 's', record.id)
        if not isinstance(result, dict) or not result.get('locator'):
            raise ValueError('Association source resolver must provide an original locator')
        return compact_locator(result['locator'])
    if kind != 'association':
        from .maintenance import _catalog_source
        result = _catalog_source(snapshot, kind + 's', record.id)
        if result is not None:
            return compact_locator(result['locator'])
    return compact_locator({'source': record.source, 'record_id': record.id})


def association_source_pack(snapshot, *, concept_ids=(), episode_ids=(), association_ids=()):
    """Read complete semantic records plus hashes; no answer or raw prose is proof."""
    records = {}
    for kind, identifiers in [('concept', concept_ids), ('episode', episode_ids),
                              ('association', association_ids)]:
        for identifier in sorted(set(identifiers)):
            record = _record(snapshot, kind, identifier)
            raw = asdict(record)
            fields = deepcopy(raw)
            if kind == 'episode':
                fields.pop('source_text')
            records[kind + ':' + identifier] = {'kind': kind, 'id': identifier, 'fields': fields,
                'record_sha256': _digest(raw), 'locator': _locator(snapshot, kind, record)}
    return {'contract': 'association-source-pack-v1', 'base_version': snapshot.base_version,
            'association_revision': snapshot.revision,
            'allowed_scopes': None if snapshot.allowed_scopes is None else list(snapshot.allowed_scopes),
            'records': records}


def validate_source_pack(snapshot, pack):
    guard = getattr(snapshot, 'assert_unchanged', None)
    if guard is not None:
        guard()
    if (not isinstance(pack, dict)
            or set(pack) != {'contract', 'base_version', 'association_revision', 'allowed_scopes', 'records'}
            or pack['contract'] != 'association-source-pack-v1'
            or pack['base_version'] != snapshot.base_version
            or pack['association_revision'] != snapshot.revision
            or pack['allowed_scopes'] != (None if snapshot.allowed_scopes is None else list(snapshot.allowed_scopes))
            or not isinstance(pack['records'], dict)):
        raise ValueError('Association proof does not match the pinned source view')
    groups = {'concept': [], 'episode': [], 'association': []}
    for key, value in pack['records'].items():
        if (not isinstance(value, dict) or value.get('kind') not in groups
                or key != value['kind'] + ':' + str(value.get('id'))):
            raise ValueError('Association proof contains an invalid record reference')
        groups[value['kind']].append(value['id'])
    current = association_source_pack(snapshot, concept_ids=groups['concept'],
        episode_ids=groups['episode'], association_ids=groups['association'])
    if current != pack:
        raise ValueError('Association evidence changed or was not read from the pinned L2 source')
    if guard is not None:
        guard()


_OP_FIELDS = {'id', 'operation', 'association', 'association_id', 'reason_code', 'reason', 'source_refs'}
_DELETE_REASONS = {'unsupported_membership', 'wrong_referent', 'duplicate'}


def _refs(value, records):
    if (not isinstance(value, list) or not value or any(not isinstance(ref, str) for ref in value)
            or len(value) != len(set(value)) or any(ref not in records for ref in value)):
        raise ValueError('Association evidence references must name unique supplied L2 records')
    return set(value)


def _window_operation_limit(operations, windows):
    if windows is None:
        return 8
    if (not isinstance(windows, list) or not windows
            or any(not isinstance(group, list) or len(group) > 8 for group in windows)):
        raise ValueError('Each Association source window allows at most eight operations')
    flattened = [identifier for group in windows for identifier in group]
    if (any(not isinstance(identifier, str) for identifier in flattened)
            or len(flattened) != len(set(flattened))
            or flattened != [row['id'] for row in operations]):
        raise ValueError('Association windows must cover every operation exactly once in order')
    return len(flattened)


def _reviewed_operations(snapshot, operations, reviews, pack, *, max_operations=8):
    if not isinstance(operations, list) or len(operations) > max_operations:
        raise ValueError('An Association task allows at most eight explicit operations')
    if not isinstance(reviews, dict) or set(reviews) != {'decisions'} or not isinstance(reviews['decisions'], list):
        raise ValueError('Association review requires per-operation decisions')
    identifiers = []
    for operation in operations:
        if not isinstance(operation, dict) or set(operation) != _OP_FIELDS:
            raise ValueError('Invalid Association operation fields')
        _text(operation['id'], 'operation.id')
        identifiers.append(operation['id'])
    decisions = {}
    for review in reviews['decisions']:
        if (not isinstance(review, dict) or set(review) != {'id', 'approved', 'reason', 'source_refs'}
                or type(review['approved']) is not bool or review['id'] in decisions):
            raise ValueError('Invalid or repeated Association review decision')
        _text(review['reason'], 'review.reason')
        decisions[review['id']] = review
    if len(identifiers) != len(set(identifiers)) or set(identifiers) != set(decisions):
        raise ValueError('Association review must decide every operation exactly once')
    current = {row.id: row for row in snapshot.associations()}
    used = set()
    approved = []
    for operation in operations:
        review = decisions[operation['id']]
        if not review['approved']:
            continue
        _text(operation['association_id'], 'association_id')
        _text(operation['reason'], 'operation.reason')
        op_refs = _refs(operation['source_refs'], pack['records'])
        review_refs = _refs(review['source_refs'], pack['records'])
        identifier = operation['association_id']
        if identifier in used:
            raise ValueError('Independent Association operations cannot modify the same ID twice')
        used.add(identifier)
        if operation['operation'] == 'add':
            if operation['reason_code'] != 'source_membership':
                raise ValueError('Association addition requires explicit source membership')
            try:
                row = Association(**operation['association'])
            except (TypeError, AttributeError) as error:
                raise ValueError('Association addition requires a complete valid record') from error
            if row.id != identifier or identifier in current or identifier in snapshot._reserved_ids:
                raise ValueError('Association addition cannot overwrite or resurrect a retired ID')
            if row.relation != 'mentions' or row.status != 'inferred':
                raise ValueError('Reviewed additions use inferred mentions membership, not causal facts')
            if any((old.concept_id, old.episode_id) ==
                   (row.concept_id, row.episode_id) for old in current.values()):
                raise ValueError('An equivalent Association membership already exists')
            required = {'concept:' + row.concept_id, 'episode:' + row.episode_id}
            snapshot.get_concept(row.concept_id)
            snapshot.get_episode(row.episode_id)
            current[identifier] = row
        elif operation['operation'] == 'delete':
            if operation['association'] is not None or operation['reason_code'] not in _DELETE_REASONS:
                raise ValueError('Association deletion requires a source error or proven duplicate')
            if identifier not in current:
                raise ValueError('Association deletion targets an absent or out-of-scope record')
            row = current[identifier]
            required = {'concept:' + row.concept_id, 'episode:' + row.episode_id,
                        'association:' + identifier}
            if operation['reason_code'] == 'duplicate':
                duplicates = {'association:' + other.id for other in current.values()
                    if other.id != row.id and (other.concept_id, other.episode_id, other.relation) ==
                    (row.concept_id, row.episode_id, row.relation)}
                if not duplicates & op_refs & review_refs:
                    raise ValueError('Duplicate removal must cite an existing retained equivalent membership')
            del current[identifier]
        else:
            raise ValueError('Only add and delete Association operations are supported')
        if not required <= op_refs or not required <= review_refs:
            raise ValueError('Association operation and review must cite both endpoints and any removed edge')
        approved.append(operation)
    removed = {item['association_id'] for item in approved if item['operation'] == 'delete'}
    for item in approved:
        if item['operation'] == 'delete' and item['reason_code'] == 'duplicate':
            original = snapshot.get_association(item['association_id'])
            retained = {'association:' + other.id for other in snapshot.associations()
                if other.id != original.id and other.id not in removed
                and (other.concept_id, other.episode_id, other.relation) ==
                    (original.concept_id, original.episode_id, original.relation)}
            if not retained & set(item['source_refs']) & set(decisions[item['id']]['source_refs']):
                raise ValueError('Duplicate removal must retain its cited equivalent membership')
    return approved


PLAN_PROMPT = (
    'Use the immutable L2 source_pack to propose at most eight independent Association add/delete '
    'operations between existing Concept and Episode IDs. Questions, answers and gaps are triggers '
    'only, never evidence. Match the concrete referent and complete qualified meaning, not names '
    'or mere co-occurrence. Add only source-supported membership using relation mentions and status '
    'inferred; cite both endpoint records. Delete only source-unsupported membership, a wrong '
    'referent, or a proven duplicate with a retained equivalent edge; cite the removed edge and '
    'both endpoints. Low usage, weak retrieval, negated events and absence from an answer do not '
    'justify deletion. Never create or rewrite Concept/Episode records or propose L1 changes. '
    'Use a distinct stable ID for each new edge, including after a past deletion. Empty operations '
    'are valid. Set each new association.source to the literal "qa-answer": this is program provenance '
    'metadata, not an L2 endpoint or evidence list; put evidence references only in source_refs. '
    'Do not invent unavailable evidence; report missing evidence in reason.'
)
REVIEW_PROMPT = (
    'Independently review this exact Association operation against the immutable L2 source_pack. '
    'The answer and proposed reasoning are not source proof. Approve only a supported Concept/Episode '
    'membership addition, or a source error/wrong referent/proven duplicate deletion. Names, frequency, '
    'retrieval usefulness and negation alone establish neither membership nor deletion. Preserve '
    'role, condition, speaker attribution and uncertainty. Cite both endpoint records and any deleted '
    'Association; duplicate removal must cite a retained equivalent Association. Return the unchanged '
    'operation ID, approval, reason and source_refs. Association.source is provenance metadata, '
    'not an L2 endpoint and not evidence; its value need not occur in source_pack. '
    'Do not rewrite or propose any other graph changes.'
)


def association_plan_schema():
    from dataclasses import fields
    text = {'type': 'string', 'minLength': 1}
    edge = {'type': 'object', 'additionalProperties': False,
        'properties': {field.name: ({'type': 'number', 'minimum': 0, 'maximum': 1}
            if field.name in {'weight', 'confidence'} else dict(text)) for field in fields(Association)},
        'required': [field.name for field in fields(Association)]}
    for field, value in (('relation', 'mentions'), ('status', 'inferred'), ('source', 'qa-answer')):
        edge['properties'][field] = {'type': 'string', 'const': value}
    common = {'id': text, 'association_id': text, 'reason': text,
        'source_refs': {'type': 'array', 'minItems': 1, 'items': text}}
    # Separate branches encode the actual operation contract without allOf or
    # conditional JSON Schema vocabulary rejected by some strict providers.
    operation = {'anyOf': [
        {'type': 'object', 'additionalProperties': False, 'properties': {**common,
            'operation': {'type': 'string', 'const': 'add'}, 'association': edge,
            'reason_code': {'type': 'string', 'const': 'source_membership'}}, 'required': sorted(_OP_FIELDS)},
        {'type': 'object', 'additionalProperties': False, 'properties': {**common,
            'operation': {'type': 'string', 'const': 'delete'}, 'association': {'type': 'null'},
            'reason_code': {'type': 'string', 'enum': sorted(_DELETE_REASONS)}}, 'required': sorted(_OP_FIELDS)}]}
    return {'type': 'object', 'additionalProperties': False, 'properties': {
        'operations': {'type': 'array', 'maxItems': 8, 'items': operation}, 'reason': text},
        'required': ['operations', 'reason']}


def association_review_schema():
    text = {'type': 'string', 'minLength': 1}
    return {'type': 'object', 'additionalProperties': False, 'properties': {
        'id': text, 'approved': {'type': 'boolean'}, 'reason': text,
        'source_refs': {'type': 'array', 'minItems': 1, 'items': text}},
        'required': ['id', 'approved', 'reason', 'source_refs']}


def _review_source_pack(operation, pack):
    """An entire operation dependency closure, not an arbitrary token slice."""
    if not isinstance(operation, dict) or set(operation) != _OP_FIELDS:
        raise ValueError('Invalid Association operation fields')
    for field in ('id', 'association_id', 'reason'):
        _text(operation[field], 'operation.' + field)
    keys = _refs(operation['source_refs'], pack['records'])
    if operation['operation'] == 'add':
        from dataclasses import fields
        if (not isinstance(operation['association'], dict)
                or set(operation['association']) != {field.name for field in fields(Association)}):
            raise ValueError('Association addition requires a complete valid record')
        edge = Association(**operation['association'])
        if edge.id != operation['association_id']:
            raise ValueError('Association ID must match its complete record')
        if (operation['reason_code'] != 'source_membership'
                or edge.relation != 'mentions' or edge.status != 'inferred'):
            raise ValueError('Association addition requires source_membership with inferred mentions')
        if edge.source != 'qa-answer':
            raise ValueError('New Association source must use the program provenance placeholder')
        if not {'concept:' + edge.concept_id, 'episode:' + edge.episode_id} <= keys:
            raise ValueError('Association addition must cite both endpoint records')
        keys.update(('concept:' + edge.concept_id, 'episode:' + edge.episode_id))
    elif operation['operation'] == 'delete':
        if operation['association'] is not None or operation['reason_code'] not in _DELETE_REASONS:
            raise ValueError('Association deletion requires a null record and a source error or proven duplicate')
        key = 'association:' + operation['association_id']
        if key not in pack['records']:
            raise ValueError('A removal must reference a supplied Association')
        edge = pack['records'][key]['fields']
        if not {key, 'concept:' + edge['concept_id'], 'episode:' + edge['episode_id']} <= keys:
            raise ValueError('Association deletion must cite the removed edge and both endpoints')
        keys.update(('concept:' + edge['concept_id'], 'episode:' + edge['episode_id']))
    else:
        raise ValueError('Unsupported Association operation')
    for key in tuple(keys):
        if key not in pack['records']:
            raise ValueError('An Association dependency is missing from the supplied L2 evidence')
        row = pack['records'][key]
        if row['kind'] == 'association':
            keys.update(('concept:' + row['fields']['concept_id'], 'episode:' + row['fields']['episode_id']))
    if not keys <= set(pack['records']):
        raise ValueError('Association evidence lacks a complete endpoint closure')
    return {**pack, 'records': {key: deepcopy(pack['records'][key]) for key in sorted(keys)}}


class AssociationWorker:
    """Own lane journal and independent planning/review, with no L1 dependencies."""

    def __init__(self, queue, repository, planner, reviewer, *, domain=None, source_locator=None,
                 review_concurrency=1):
        if getattr(queue, 'lane', 'association') != 'association':
            raise ValueError('Association worker requires its own association queue')
        self.queue, self.repository = queue, repository
        self.planner, self.reviewer = planner, reviewer
        self.domain, self.source_locator = domain, source_locator
        from .review_parallel import validate_review_concurrency
        self.review_concurrency = validate_review_concurrency(review_concurrency)

    def _review_item(self, job_id, stage, event, operation, pack, *, window=None):
        review_pack = _review_source_pack(operation, pack)
        request = {'task': 'review_answer_association', 'event_id': event.id,
            'source_pack': review_pack, 'operation': operation, '_system_prompt': REVIEW_PROMPT,
            '_output_schema': association_review_schema()}
        if window is not None:
            request['window'] = window
            check_model_request(self.reviewer, request)
        review = self.queue.step(job_id, stage, request, self.reviewer)
        if isinstance(review, dict) and review.get('approved') is True:
            _refs(review.get('source_refs'), review_pack['records'])
        return review

    def _publish_prepared(self, job_id, event, snapshot, publication):
        if (publication['event_id'] != event.id
                or publication['previous_revision'] != snapshot.revision):
            raise ValueError('Association publication head changed; no automatic re-proposal')
        revision = self.repository.publish(snapshot, publication['operations'], publication['reviews'],
            source_pack=publication['source_pack'], event_id=event.id,
            **({'operation_windows': publication['operation_windows']}
               if 'operation_windows' in publication else {}))
        outcome = {**publication['summary'], 'association_revision': revision}
        if revision != snapshot.revision:
            outcome['status'] = 'published'
        else:
            outcome['status'] = 'deferred' if outcome['deferred'] else 'no_change'
        self.queue.finish(job_id, 'deferred' if outcome['status'] == 'deferred' else 'completed', outcome)
        return outcome

    def _run_windowed(self, job_id, event, snapshot, full_pack):
        """Checkpoint one bounded task at a time; commit all reviewed windows once."""
        from .answer_growth import _model_binding
        models = {'planner': _model_binding(self.planner), 'reviewer': _model_binding(self.reviewer)}
        raw = {key: deepcopy(event.source_pack[key]) for key in ('concepts', 'episodes', 'locators')}
        concept_ids = {row['id'] for row in raw['concepts']}
        episode_ids = {row['id'] for row in raw['episodes']}
        raw['associations'] = [asdict(row) for row in snapshot.associations()
            if row.concept_id in concept_ids and row.episode_id in episode_ids]
        def pack_for(part):
            concepts = {row['id'] for row in part['concepts']}
            episodes = {row['id'] for row in part['episodes']}
            # All existing edges of an included endpoint pair stay together,
            # including duplicate edges needed for a supported deletion.
            associations = {row['id'] for row in raw['associations']
                            if row['concept_id'] in concepts and row['episode_id'] in episodes}
            keys = ({'concept:' + key for key in concepts} | {'episode:' + key for key in episodes}
                    | {'association:' + key for key in associations})
            return {**full_pack, 'records': {key: deepcopy(full_pack['records'][key]) for key in sorted(keys)}}
        def request_for(part, ordinal, total):
            return {'task': 'plan_answer_associations', 'event_id': event.id,
                'trigger': {'questions': list(event.questions), 'answer': event.answer, 'gaps': list(event.gaps)},
                'source_pack': pack_for(part), 'window': window_metadata(raw, part, ordinal, total),
                '_system_prompt': PLAN_PROMPT, '_output_schema': association_plan_schema()}
        saved = self.queue.saved(job_id, 'window_manifest')
        if saved is None:
            # Association creation must consider unlinked concepts as well. A
            # window keeps one full Episode and a complete subset of Concepts;
            # every captured Concept/Episode pair remains a candidate once.
            parts = []
            count = max(1, len(raw['episodes']) * (len(raw['concepts']) + len(raw['associations'])))
            for episode in raw['episodes']:
                episode_pack = {**raw, 'episodes': [episode], 'associations': [row for row in raw['associations']
                    if row['episode_id'] == episode['id']]}
                parts.extend(partition_source_pack(episode_pack,
                    lambda part: check_model_request(self.planner, request_for(part, count, count)),
                    repeat_episode_ids=[episode['id']]))
            manifest = {'version': 1, 'association_revision': snapshot.revision,
                        'source_pack_sha256': _digest(full_pack), 'models': models, 'parts': parts}
            self.queue.checkpoint(job_id, 'window_manifest', manifest)
        else:
            manifest = saved['response']
        if (manifest['association_revision'] != snapshot.revision
                or manifest['source_pack_sha256'] != _digest(full_pack) or manifest['models'] != models):
            raise ValueError('Windowed Association head or source changed; no automatic re-proposal')
        parts, results = manifest['parts'], []
        for ordinal, part in enumerate(parts):
            stage = f'window-{ordinal:06d}'
            completed = self.queue.saved(job_id, stage + '-result')
            if completed is not None:
                results.append(completed['response'])
                continue
            request = request_for(part, ordinal, len(parts))
            check_model_request(self.planner, request)
            plan = self.queue.step(job_id, stage + '-proposal', request, self.planner)
            if not isinstance(plan, dict) or set(plan) != {'operations', 'reason'}:
                raise ValueError('Invalid Association proposal response')
            _text(plan['reason'], 'plan.reason')
            if not isinstance(plan['operations'], list) or len(plan['operations']) > 8:
                raise ValueError('Association proposal exceeds the bounded operation count')
            pack = request['source_pack']
            operations = deepcopy(plan['operations'])
            for operation in operations:
                _review_source_pack(operation, pack)
                operation['id'] = f'w{ordinal:06d}-' + operation['id']
                if operation['operation'] == 'add' and operation['association_id'] not in snapshot._reserved_ids:
                    identifier = f"qa-{event.id}-w{ordinal:06d}-" + operation['association_id']
                    operation['association_id'] = identifier
                    operation['association']['id'] = identifier
            decisions, reviewed_operations, deferred = [], [], []
            from .review_parallel import ReviewCalls
            with ReviewCalls(len(operations), lambda position: self._review_item(job_id,
                    stage + f'-review-{position:03d}', event, operations[position], pack, window=request['window']),
                    self.review_concurrency) as pending:
                for position, operation in enumerate(operations):
                    try:
                        review = pending.get(position)
                    except TokenBudgetError as error:
                        deferred.append({'id': operation['id'], 'reason': str(error), 'error_type': type(error).__name__})
                        continue
                    decisions.append(review)
                    reviewed_operations.append(operation)
            reviews = {'decisions': decisions}
            _reviewed_operations(snapshot, reviewed_operations, reviews, pack)
            result = {'operations': reviewed_operations, 'reviews': reviews, 'deferred': deferred}
            self.queue.checkpoint(job_id, stage + '-result', result)
            results.append(result)
            if ordinal + 1 < len(parts):
                outcome = {'status': 'window_pending', 'event_id': event.id,
                    'completed_windows': ordinal + 1, 'total_windows': len(parts),
                    'association_revision': snapshot.revision}
                self.queue.requeue(job_id, outcome)
                return outcome
        operations = [operation for result in results for operation in result['operations']]
        decisions = [decision for result in results for decision in result['reviews']['decisions']]
        windows = [[operation['id'] for operation in result['operations']] for result in results]
        reviews = {'decisions': decisions}
        _reviewed_operations(snapshot, operations, reviews, full_pack,
                             max_operations=_window_operation_limit(operations, windows))
        publication = {'event_id': event.id, 'previous_revision': snapshot.revision,
            'operations': operations, 'operation_windows': windows, 'reviews': reviews, 'source_pack': full_pack,
            'summary': {'accepted': sum(row['approved'] for row in decisions),
                'rejected': sum(not row['approved'] for row in decisions),
                'deferred': [item for result in results for item in result['deferred']],
                'completed_windows': len(parts), 'total_windows': len(parts)}}
        self.queue.checkpoint(job_id, 'association_publication', publication)
        return self._publish_prepared(job_id, event, snapshot, publication)

    def run_once(self, base_store, *, base_version, allowed_scopes=None, domain=None):
        claimed = self.queue.claim()
        if claimed is None:
            return None
        job_id, event = claimed
        try:
            from .answer_growth import check_event_scope
            from .token_budget import TokenBudgetError
            if self.domain is not None and domain is not None and self.domain != domain:
                raise ValueError('Association worker is bound to another memory domain')
            expected_domain = self.domain if domain is None else domain
            check_event_scope(event, base_version=base_version, domain=expected_domain,
                              allowed_scopes=allowed_scopes)
            source_view = getattr(self, 'source_view', None)
            scopes = _scopes(event.scopes)
            if source_view is None and event.scopes is not None and allowed_scopes is None:
                raise ValueError('Scoped Association events require an authorized source view')
            authorized_base = source_view(event) if source_view is not None else None
            event.verify_sources(authorized_base if authorized_base is not None else base_store)
            prepared = self.queue.saved(job_id, 'association_publication')
            committed = self.repository.matches_publication(event.id, base_version=base_version)
            if committed is not None:
                summary = {}
                if prepared is not None:
                    publication = prepared['response']
                    if self.repository.matches_publication(event.id, base_version=base_version,
                            operations=publication['operations'], reviews=publication['reviews'],
                            source_pack=publication['source_pack']) != committed:
                        raise ValueError('Committed Association publication differs from its prepared receipt')
                    summary = publication['summary']
                outcome = {**summary, 'status': 'published', 'association_revision': committed, 'recovered': True}
                self.queue.finish(job_id, 'completed', outcome)
                return outcome
            snapshot = self.repository.snapshot(base_store, base_version=base_version,
                allowed_scopes=None, source_locator=self.source_locator)
            if authorized_base is not None:
                # The authorization view may already carry current additions.
                # Reapply the full overlay exactly once over immutable base
                # edges, while using that view solely as endpoint authority.
                authority = authorized_base
                class EndpointView:
                    def associations(self):
                        concepts = {row.id for row in authority.concepts()}
                        episodes = {row.id for row in authority.episodes()}
                        return tuple(row for row in base_store.associations()
                                     if row.concept_id in concepts and row.episode_id in episodes)

                    def __getattr__(self, name):
                        return getattr(authority, name)
                authorized_base = EndpointView()
                snapshot = AssociationSnapshot(authorized_base, revision=snapshot.revision,
                    base_version=snapshot.base_version, document=snapshot.overlay_document(),
                    content_digest=snapshot.content_digest, repository_id=snapshot.repository_id,
                    allowed_scopes=scopes, reserved_ids=snapshot._reserved_ids)
                snapshot.source_locator = self.source_locator
            elif event.scopes is not None:
                authorized = _scoped_base(base_store, scopes)
                authorized.source_guard = getattr(base_store, 'source_guard', None)
                snapshot = AssociationSnapshot(authorized, revision=snapshot.revision,
                    base_version=snapshot.base_version, document=snapshot.overlay_document(),
                    content_digest=snapshot.content_digest, repository_id=snapshot.repository_id,
                    allowed_scopes=scopes, reserved_ids=snapshot._reserved_ids)
                snapshot.source_locator = self.source_locator
            event.verify_sources(snapshot)
            if prepared is not None:
                # The complete reviewed subset (including deferred item IDs)
                # is durable before publication. A crash here can retry only
                # the atomic local commit, never a failed/unknown model call.
                return self._publish_prepared(job_id, event, snapshot, prepared['response'])
            supplied = event.source_pack
            concepts = {row['id'] for row in supplied['concepts']}
            episodes = {row['id'] for row in supplied['episodes']}
            if not concepts or not episodes:
                outcome = {'status': 'deferred', 'reason': 'Association maintenance requires both existing endpoint types',
                           'association_revision': snapshot.revision}
                self.queue.finish(job_id, 'deferred', outcome)
                return outcome
            associations = [row.id for row in snapshot.associations()
                            if row.concept_id in concepts and row.episode_id in episodes]
            pack = association_source_pack(snapshot, concept_ids=concepts, episode_ids=episodes,
                                           association_ids=associations)
            request = {'task': 'plan_answer_associations', 'event_id': event.id,
                'trigger': {'questions': list(event.questions), 'answer': event.answer, 'gaps': list(event.gaps)},
                'source_pack': pack, '_system_prompt': PLAN_PROMPT,
                '_output_schema': association_plan_schema()}
            windowed = self.queue.saved(job_id, 'window_manifest') is not None
            if not windowed:
                try:
                    check_model_request(self.planner, request)
                except TokenBudgetError:
                    windowed = True
            if windowed:
                return self._run_windowed(job_id, event, snapshot, pack)
            plan = self.queue.step(job_id, 'proposal', request, self.planner)
            if not isinstance(plan, dict) or set(plan) != {'operations', 'reason'}:
                raise ValueError('Invalid Association proposal response')
            _text(plan['reason'], 'plan.reason')
            if not isinstance(plan['operations'], list) or len(plan['operations']) > 8:
                raise ValueError('Association proposal exceeds the bounded operation count')
            decisions, reviewed_operations, deferred = [], [], []
            from .review_parallel import ReviewCalls
            with ReviewCalls(len(plan['operations']), lambda position: self._review_item(job_id,
                    f'review-{position:03d}', event, plan['operations'][position], pack),
                    self.review_concurrency) as pending:
                for ordinal, operation in enumerate(plan['operations']):
                    try:
                        review = pending.get(ordinal)
                    except TokenBudgetError as error:
                        deferred.append({'id': operation['id'], 'reason': str(error),
                                         'error_type': type(error).__name__})
                        continue
                    decisions.append(review)
                    reviewed_operations.append(operation)
            reviews = {'decisions': decisions}
            # Validate complete returned decisions before recording a program
            # receipt. Deferred items have no invented approval or rejection.
            _reviewed_operations(snapshot, reviewed_operations, reviews, pack)
            publication = {'event_id': event.id, 'previous_revision': snapshot.revision,
                'operations': reviewed_operations, 'reviews': reviews, 'source_pack': pack,
                'summary': {'accepted': sum(row['approved'] for row in decisions),
                            'rejected': sum(not row['approved'] for row in decisions),
                            'deferred': deferred}}
            self.queue.checkpoint(job_id, 'association_publication', publication)
            return self._publish_prepared(job_id, event, snapshot, publication)
        except Exception as error:
            # Unknown dispatches remain failed/explicit, never silently replayed.
            from .answer_growth import NotDispatchedOutcome, RateLimitedOutcome, UnknownOutcomeError
            if isinstance(error, NotDispatchedOutcome):
                outcome = {'status': 'pending', 'stage': error.stage,
                           'reason': str(error), 'not_dispatched_receipt': error.receipt}
                self.queue.requeue(job_id, outcome)
                return outcome
            if isinstance(error, RateLimitedOutcome):
                outcome = {'status': 'rate_limited', 'stage': error.stage,
                           'reason': str(error), 'failure_receipt': error.receipt}
                self.queue.requeue(job_id, outcome)
                return outcome
            status = ('uncertain' if isinstance(error, UnknownOutcomeError) else
                      'deferred' if ('budget' in type(error).__name__.lower()
                                     or 'exceed' in str(error).lower()) else 'failed')
            outcome = {'status': status, 'error_type': type(error).__name__, 'reason': str(error)}
            self.queue.finish(job_id, status, outcome)
            return outcome
