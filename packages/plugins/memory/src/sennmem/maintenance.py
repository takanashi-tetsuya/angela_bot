"""Reviewed, versioned changes to the abstract navigation layer only.

The published memory is never edited. A sidecar stores complete L1 versions;
each retrieval pins one version before model exploration begins. Publishing an
approved plan can therefore affect only a later retrieval.
"""
from __future__ import annotations

from copy import copy, deepcopy
from contextlib import closing
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from uuid import uuid4

from .types import ExplorationEdge, HardLink, IndexNode
from ._navigation_cache import NAVIGATION_CACHE, NavigationPayload, file_signature, thaw


L1_TABLES = ('index_nodes', 'exploration_edges', 'hardlinks')
OPERATIONS = ('merge', 'split', 'add', 'delete')
_OP_FIELDS = {'operation', 'source_ids', 'nodes', 'remove_edge_ids', 'edges',
              'remove_hardlink_ids', 'hardlinks', 'reason'}
PLAN_PROMPT = (
    'Plan only changes to the supplied first-layer navigation graph using merge, split, add, delete. '
    'Use the exploration observations as suggestions, not facts. Never create or change second-layer '
    'Concepts, Episodes or Associations. Every removed node, exploration edge and hardlink must be '
    'explicit; every replacement, including structural relation participants and hardlink allocation, '
    'must be present in the plan. The supplied graph can be a complete incident neighborhood of a larger '
    'index; only mutable_node_ids may be removed or replaced, and only supplied link IDs may be removed. '
    'Allocate hardlinks only to target_kind/target_id pairs already present in the supplied hardlinks. '
    'Other supplied nodes give read-only context. Preserve structural reference integrity. An approved prior merge or '
    'split is an advisory indication of lower suspicion without strong new grounds; it is never a '
    'prohibition on another operation. To change a node or an exploration edge while retaining its identity, '
    'delete then add the same stable ID in one atomic plan, with all necessary explicit link replacements. '
    'A merge or split may retain a source ID in its outputs. Every source hardlink target must remain '
    'allocated across the output-node union of that merge or split; link IDs may change and duplicate '
    'targets may be combined. Deliberate link removal requires a separate explicit delete operation. '
    'Use the complete source_pack, including original Episode text, speakers or explicit unknown speaker '
    'status, associations and source locators, as the authority for semantic changes. Names alone do not '
    'establish person identity. A person split must allocate known Concept members explicitly; keep '
    'uncertain membership unallocated or shared rather than inventing a partition. '
    'Empty operations are allowed. Explain the source-bound grounds for each change.'
)
REVIEW_PROMPT = (
    'Independently review the exact proposed navigation-layer changes against the supplied pinned '
    'graph and observations. Approve only justified changes with complete explicit edge, structural '
    'participant and hardlink allocation to supplied target pairs, and no changes to second-layer facts. Prior approved merge '
    'and split marks are advisory, not prohibitions. Return an approval boolean and a reason; do not '
    'rewrite the proposal. Independently inspect source_pack original text, speaker status, associations '
    'and locators; reject unsupported identity or relation claims and uncertain forced person assignments. '
    'Observations and prior model decisions are not source evidence. An approval becomes visible only '
    'to subsequent retrievals.'
)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _digest(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{field} must be nonempty text')


def _ids(value, field):
    if (not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value)
            or len(set(value)) != len(value)):
        raise ValueError(f'{field} must contain unique nonempty IDs')
    return value


def _node(row):
    if not isinstance(row, dict):
        raise ValueError('Navigation nodes must be objects')
    row = deepcopy(row)
    if 'participants' in row or 'direction' in row:
        return IndexNode.structured(**row)
    return IndexNode(**row)


def _navigation(document, base):
    """Validate the entire replacement L1 without copying or modifying L2."""
    if not isinstance(document, dict) or set(document) != set(L1_TABLES):
        raise ValueError('Only the three first-layer navigation collections are allowed')
    result = {}
    for table, record_type in [('index_nodes', _node), ('exploration_edges', ExplorationEdge),
                               ('hardlinks', HardLink)]:
        if not isinstance(document[table], list):
            raise ValueError('Navigation collections must be arrays')
        try:
            records = [record_type(row) if table == 'index_nodes' else record_type(**row)
                       for row in document[table]]
        except (TypeError, AttributeError) as error:
            raise ValueError(f'Malformed navigation record in {table}') from error
        if len({record.id for record in records}) != len(records):
            raise ValueError(f'Duplicate navigation IDs in {table}')
        result[table] = {record.id: record for record in records}
    nodes = result['index_nodes']
    dependencies = {}
    for node in nodes.values():
        structure = getattr(node, 'structure', None)
        if structure:
            references = {participant['node_id'] for participant in structure['participants']}
            for participant in structure['participants']:
                if participant['node_id'] not in nodes:
                    raise ValueError('A structural participant points to an absent abstract node')
            if node.kind == 'meta_relation' and any(nodes[key].kind not in ('relation', 'meta_relation')
                                                     for key in references):
                raise ValueError('A meta_relation must reference relation or meta_relation participants')
            dependencies[node.id] = {key for key in references
                                     if nodes[key].kind in ('relation', 'meta_relation')}
    pending = {key: set(value) for key, value in dependencies.items()}
    while pending:
        leaves = {key for key, value in pending.items() if not value}
        if not leaves:
            raise ValueError('Abstract-node structural references contain a cycle')
        pending = {key: value - leaves for key, value in pending.items() if key not in leaves}
    for edge in result['exploration_edges'].values():
        if edge.source_id not in nodes or edge.target_id not in nodes:
            raise ValueError('An exploration edge points to an absent abstract node; rewiring must be explicit')
    for link in result['hardlinks'].values():
        if link.abstract_id not in nodes:
            raise ValueError('A hardlink points to an absent abstract node; allocation must be explicit')
        try:
            (base.get_concept if link.target_kind == 'concept' else base.get_episode)(link.target_id)
        except KeyError as error:
            raise ValueError('A hardlink points to an absent second-layer target') from error
    return {table: [asdict(row) for _, row in sorted(records.items())]
            for table, records in result.items()}


def apply_plan(snapshot, plan):
    """Produce a validated L1 replacement. No store or snapshot is mutated."""
    if not isinstance(plan, dict) or set(plan) != {'operations', 'reason'}:
        raise ValueError('A change plan requires exactly operations and reason')
    _text(plan['reason'], 'Plan reason')
    if not isinstance(plan['operations'], list):
        raise ValueError('Plan operations must be an array')
    rows = {table: {row['id']: deepcopy(row) for row in values}
            for table, values in snapshot.navigation_document().items()}
    for operation in plan['operations']:
        if not isinstance(operation, dict) or set(operation) != _OP_FIELDS:
            raise ValueError('A navigation operation has invalid fields')
        kind = operation['operation']
        if kind not in OPERATIONS:
            raise ValueError('Only merge, split, add and delete operations are allowed')
        _text(operation['reason'], 'Operation reason')
        sources = _ids(operation['source_ids'], 'source_ids')
        if any(identifier not in rows['index_nodes'] for identifier in sources):
            raise ValueError('Operation source node does not exist')
        source_targets = {(row['target_kind'], row['target_id']) for row in rows['hardlinks'].values()
                          if row['abstract_id'] in sources} if kind in ('merge', 'split') else set()
        if not isinstance(operation['nodes'], list):
            raise ValueError('Operation nodes must be an array')
        new_nodes = [asdict(_node(row)) for row in operation['nodes']]
        ids = [node['id'] for node in new_nodes]
        if len(set(ids)) != len(ids):
            raise ValueError('Duplicate output node IDs')
        if kind == 'merge' and not (len(sources) >= 2 and len(ids) == 1):
            raise ValueError('merge requires at least two source nodes and exactly one output node')
        if kind == 'split' and not (len(sources) == 1 and len(ids) >= 2):
            raise ValueError('split requires one source node and at least two output nodes')
        if kind == 'add' and sources:
            raise ValueError('add cannot remove or replace existing nodes')
        if kind == 'delete' and ids:
            raise ValueError('delete cannot create nodes')
        if any(identifier in rows['index_nodes'] and identifier not in sources for identifier in ids):
            raise ValueError('Output nodes cannot overwrite unrelated existing identities')
        for identifier in sources:
            del rows['index_nodes'][identifier]
        rows['index_nodes'].update({row['id']: row for row in new_nodes})
        for table, remove_field, put_field, cls in [
            ('exploration_edges', 'remove_edge_ids', 'edges', ExplorationEdge),
            ('hardlinks', 'remove_hardlink_ids', 'hardlinks', HardLink),
        ]:
            removes = _ids(operation[remove_field], remove_field)
            if any(identifier not in rows[table] for identifier in removes):
                raise ValueError('An explicitly removed navigation link does not exist')
            if not isinstance(operation[put_field], list):
                raise ValueError('Replacement navigation links must be arrays')
            try:
                puts = [asdict(cls(**row)) for row in operation[put_field]]
            except TypeError as error:
                raise ValueError('Invalid replacement navigation link') from error
            put_ids = [row['id'] for row in puts]
            if len(set(put_ids)) != len(put_ids):
                raise ValueError('Duplicate replacement navigation link IDs')
            if any(identifier in rows[table] and identifier not in removes for identifier in put_ids):
                raise ValueError('Replacing an existing link requires its explicit removal')
            if kind == 'add' and removes:
                raise ValueError('add cannot remove existing links')
            if kind == 'delete' and puts:
                raise ValueError('delete cannot create replacement links')
            for identifier in removes:
                del rows[table][identifier]
            rows[table].update({row['id']: row for row in puts})
        if kind in ('merge', 'split'):
            output_targets = {(row['target_kind'], row['target_id']) for row in rows['hardlinks'].values()
                              if row['abstract_id'] in ids}
            if not source_targets <= output_targets:
                raise ValueError('merge/split must preserve every source hardlink target across its output-node union')
        if not (sources or ids or operation['remove_edge_ids'] or operation['edges']
                or operation['remove_hardlink_ids'] or operation['hardlinks']):
            raise ValueError('A navigation operation must change something')
    return _navigation({table: list(values.values()) for table, values in rows.items()}, snapshot._base)


class NavigationSnapshot:
    """Frozen L1 with read-only delegation to the caller's pinned L2 store."""

    def __init__(self, base, version, base_version, document, history, *, content_digest=None,
                 repository_id=None, payload=None, cache_status='uncached_view'):
        self._base = base
        self.version = version
        self.base_version = base_version
        self.content_digest = content_digest or _digest(document)
        self.repository_id = repository_id
        self._payload = (payload if payload is not None else
                         NavigationPayload.create(document, history, node_factory=_node))
        self.cache_status = cache_status
        self.cache_estimated_bytes = self._payload.estimated_bytes

    def navigation_document(self):
        return {'index_nodes': [asdict(row) for row in self._payload.nodes],
                'exploration_edges': [asdict(row) for row in self._payload.edges],
                'hardlinks': [asdict(row) for row in self._payload.links]}

    def processed_history(self):
        return thaw(self._payload.history)

    def index_nodes(self):
        return [copy(row) for row in self._payload.nodes]

    def get_index_node(self, identifier):
        return copy(self._payload.node_by_id[identifier])

    def exploration_edges(self):
        return [copy(row) for row in self._payload.edges]

    def get_exploration_edge(self, identifier):
        return copy(self._payload.edge_by_id[identifier])

    def hardlinks(self, abstract_id=None):
        return [copy(row) for row in (self._payload.links if abstract_id is None else
                                     self._payload.links_by_abstract.get(abstract_id, ()))]

    def export_document(self):
        return {**self._base.export_document(), **self.navigation_document()}

    def statistics(self):
        return {**self._base.statistics(), 'index_nodes': len(self._payload.nodes),
                'exploration_edges': len(self._payload.edges), 'hardlinks': len(self._payload.links)}

    def __getattr__(self, name):
        if name.startswith('_') or name.startswith('put_') or name in {'import_document', 'close'}:
            raise AttributeError('A navigation snapshot is read-only')
        return getattr(self._base, name)


class NavigationRepository:
    """Atomic sidecar versions; concurrent plans use compare-and-swap."""

    def __init__(self, path, *, identity_constraints=None):
        self.path = Path(path)
        self.identity_constraints = identity_constraints
        expected = {'versions': {'version', 'base_version', 'document', 'digest', 'plan', 'review'},
                    'processed': {'id', 'version', 'operation', 'source_ids', 'result_ids', 'reason'}}
        from .sidecar import validate_existing_sidecar, stamp_sidecar
        validate_existing_sidecar(self.path, expected)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        initialized = False
        if self.path.exists() and self.path.stat().st_size:
            with closing(sqlite3.connect(self.path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
                initialized = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                         "AND name='versions'").fetchone() is not None
        if not initialized:
            with closing(sqlite3.connect(self.path)) as db, db:
                db.executescript('''
                    CREATE TABLE IF NOT EXISTS versions(
                        version INTEGER PRIMARY KEY, base_version TEXT NOT NULL,
                        document TEXT NOT NULL, digest TEXT NOT NULL, plan TEXT, review TEXT);
                    CREATE TABLE IF NOT EXISTS processed(
                        id INTEGER PRIMARY KEY, version INTEGER NOT NULL,
                        operation TEXT NOT NULL, source_ids TEXT NOT NULL,
                        result_ids TEXT NOT NULL, reason TEXT NOT NULL);
                ''')
        if self.path.stat().st_mode & 0o777 != 0o600:
            self.path.chmod(0o600)
        stamp_sidecar(self.path, expected)

    def snapshot(self, base_store, *, base_version=None):
        if getattr(base_store, 'path', ':memory:') != ':memory:':
            if Path(base_store.path).resolve() == self.path.resolve():
                raise ValueError('The navigation sidecar must be separate from the published memory')
        if base_version is None:
            # Explicit release hashes avoid this initial serialization in production.
            exported = base_store.export_document()
            base_version = _digest(exported)
        _text(base_version, 'base_version')
        location = self.path.resolve(strict=True)
        # This connection owns only one short read. It is closed before a
        # concurrent cache fill can wait, and before any model is called.
        with closing(sqlite3.connect(location.as_uri() + '?mode=ro', uri=True)) as db:
            row = db.execute('SELECT version,base_version,digest FROM versions '
                             'ORDER BY version DESC LIMIT 1').fetchone()
        if row is None:
            row = self._initialize(base_store, base_version)
        if row[1] != base_version:
            raise ValueError('Navigation sidecar belongs to a different second-layer release')
        signature = file_signature(location)
        key = (str(location), signature[0][:2], base_version, row[0], row[2])
        from .execution import get_current_execution
        execution = get_current_execution()
        payload, status = NAVIGATION_CACHE.get_or_load(key, signature,
            lambda: self._load_payload(location, row),
            checkpoint=execution.checkpoint if execution is not None else None)
        return NavigationSnapshot(base_store, row[0], base_version, None, None,
            content_digest=row[2], repository_id=str(location), payload=payload, cache_status=status)

    def _initialize(self, base_store, base_version):
        # Serialization is needed once for a new sidecar, never per recall.
        document = _navigation({key: [asdict(record) for record in getattr(base_store, key)()]
                                for key in L1_TABLES}, base_store)
        encoded, digest = _json(document), _digest(document)
        with closing(sqlite3.connect(self.path.resolve().as_uri() + '?mode=rw', uri=True)) as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT version,base_version,digest FROM versions '
                             'ORDER BY version DESC LIMIT 1').fetchone()
            if row is None:
                db.execute('INSERT INTO versions VALUES(0,?,?,?,?,?)',
                           (base_version, encoded, digest, None, None))
                row = (0, base_version, digest)
            db.commit()
        return row

    def _load_payload(self, location, head):
        with closing(sqlite3.connect(location.as_uri() + '?mode=ro', uri=True)) as db:
            db.execute('BEGIN')
            row = db.execute('SELECT base_version,document,digest FROM versions WHERE version=?',
                             (head[0],)).fetchone()
            if row is None or row[0] != head[1] or row[2] != head[2]:
                raise ValueError('Navigation sidecar version changed during loading')
            document = json.loads(row[1])
            if _digest(document) != row[2]:
                raise ValueError('Navigation sidecar version digest mismatch')
            history = self._history(db, head[0])
        return NavigationPayload.create(document, history, node_factory=_node)

    @staticmethod
    def _history(db, version):
        return [{'version': row[0], 'operation': row[1], 'source_ids': json.loads(row[2]),
                 'result_ids': json.loads(row[3]), 'reason': row[4], 'advisory_only': True}
                for row in db.execute('SELECT version,operation,source_ids,result_ids,reason '
                                      'FROM processed WHERE version<=? ORDER BY id', (version,))]

    def matches_publication(self, *, base_version, previous_version, plan, review, source_proof=None):
        """Prove a commit after a worker died before updating its own receipt."""
        with closing(sqlite3.connect(self.path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
            row = db.execute('SELECT base_version,document,digest,plan,review FROM versions WHERE version=?',
                             (previous_version + 1,)).fetchone()
        if not row or row[0] != base_version or _digest(json.loads(row[1])) != row[2] or row[3] != _json(plan):
            return False
        receipt = json.loads(row[4])
        if isinstance(receipt, dict) and receipt.get('contract') == 'sennmem-source-bound-review-v1':
            return (receipt.get('review') == review and
                    (source_proof is None or receipt.get('source_pack_digest') == source_proof))
        return source_proof is None and receipt == review

    def publish(self, snapshot, plan, review, *, identity_constraints=None, source_proof=None, source_pack=None,
                source_resolver=None):
        from .execution import get_current_execution
        execution = get_current_execution()
        if execution is not None:
            execution.checkpoint()
        if (not isinstance(review, dict) or set(review) != {'approved', 'reason'}
                or type(review['approved']) is not bool):
            raise ValueError('Review must contain exactly an approval boolean and reason')
        _text(review['reason'], 'Review reason')
        if not review['approved']:
            raise ValueError('A rejected navigation plan cannot be published')
        document = apply_plan(snapshot, plan)
        if not plan['operations']:
            return snapshot.version
        from .identity_constraints import (IdentityConstraints, person_split_separations,
                                          source_pack_member_signatures)
        separations = person_split_separations(snapshot, plan, document)
        identity_constraints = identity_constraints or self.identity_constraints
        if separations and identity_constraints is None:
            identity_constraints = IdentityConstraints(self.path.with_name(self.path.stem + '.identities.sqlite'))
        member_signatures = None
        if source_pack is not None:
            if (source_proof != _digest(source_pack) or source_pack['base_version'] != snapshot.base_version
                    or source_pack['navigation_version'] != snapshot.version):
                raise ValueError('Publication source proof differs from the exact reviewed source pack')
            members = {identifier for separation in separations for group in separation['groups'] for identifier in group}
            members.update(item['target_id'] for separation in separations for item in separation['pending']
                           if item['target_kind'] == 'concept')
            member_signatures = source_pack_member_signatures(source_pack, members)
        with closing(sqlite3.connect(self.path)) as db, db:
            if separations:
                identity_constraints.attach(db, navigation_path=self.path)
            db.execute('BEGIN IMMEDIATE')
            if execution is not None:
                execution.checkpoint()
            row = db.execute('SELECT version,base_version,digest FROM versions ORDER BY version DESC LIMIT 1').fetchone()
            if row != (snapshot.version, snapshot.base_version, _digest(snapshot.navigation_document())):
                raise ValueError('Navigation changed since this retrieval; plan must be proposed and reviewed again')
            if source_pack is not None:
                validate_current_source_pack(snapshot, source_pack, source_resolver=source_resolver)
            if execution is not None:
                execution.checkpoint()
            version = snapshot.version + 1
            db.execute('INSERT INTO versions VALUES(?,?,?,?,?,?)',
                       (version, snapshot.base_version, _json(document), _digest(document),
                        _json(plan), _json(review if source_pack is None else {
                            'contract': 'sennmem-source-bound-review-v1', 'review': deepcopy(review),
                            'source_pack_digest': source_proof})))
            for operation in plan['operations']:
                if operation['operation'] in ('merge', 'split'):
                    db.execute('INSERT INTO processed(version,operation,source_ids,result_ids,reason) '
                               'VALUES(?,?,?,?,?)', (version, operation['operation'],
                               _json(operation['source_ids']), _json([row['id'] for row in operation['nodes']]),
                               operation['reason']))
            for separation in separations:
                identity_constraints.record_separation(
                    decision_id=_digest({'base_version': snapshot.base_version, 'version': version,
                                         'navigation_content_digest': snapshot.content_digest,
                                         'plan': plan, 'review': review, 'source_proof': source_proof,
                                         'ordinal': separation['ordinal']}),
                    base_version=snapshot.base_version, navigation_version=version,
                    groups=separation['groups'], pending=separation['pending'],
                    provenance={'plan_digest': _digest(plan), 'review': review,
                                'source_ids': separation['source_ids'],
                                'member_signature_contract': 'sennmem-person-l2-source-v1',
                                'member_source_signatures': member_signatures,
                                'source_proof': source_proof}, db=db)
            if execution is not None:
                # This is the irreversible boundary. Keep the final stop check
                # and SQLite commit together; earlier cancellation rolls back
                # both attached sidecars, while an established commit is never
                # relabeled as a failed semantic attempt.
                with execution.lock:
                    execution.checkpoint()
                    db.commit()
        NAVIGATION_CACHE.invalidate(str(self.path.resolve()))
        return version


class MaintenanceService:
    def __init__(self, repository, planner, reviewer, *, source_resolver=None,
                 max_chars=160_000, identity_constraints=None):
        for backend in (planner, reviewer):
            if not callable(getattr(backend, 'request', None)):
                raise ValueError('Maintenance requires explicit planner and reviewer model backends')
        if getattr(planner, 'purpose', 'main_extraction') != 'main_extraction':
            raise ValueError('Navigation planning must use configured main_extraction')
        if getattr(reviewer, 'purpose', 'main_review') != 'main_review':
            raise ValueError('Navigation approval must use configured main_review')
        self.repository, self.planner, self.reviewer = repository, planner, reviewer
        self.source_resolver, self.max_chars = source_resolver, max_chars
        self.identity_constraints = identity_constraints

    def process(self, snapshot, observations):
        if not isinstance(observations, list) or any(not isinstance(row, dict) for row in observations):
            raise ValueError('Exploration observations must be an array')
        if not any(row.get('questionable_edges') or row.get('node_proposals') for row in observations):
            return {'status': 'no_changes', 'previous_version': snapshot.version,
                    'next_version': snapshot.version}
        latest = self.repository.snapshot(snapshot._base, base_version=snapshot.base_version)
        if latest.version != snapshot.version:
            return {'status': 'blocked', 'reason': 'Navigation version is stale; no automatic replan',
                    'previous_version': snapshot.version, 'next_version': latest.version}
        try:
            context = maintenance_source_context(snapshot, observations,
                source_resolver=self.source_resolver, max_chars=self.max_chars)
        except SourcePackBlocked as error:
            return {'status': 'blocked', 'reason': str(error), 'previous_version': snapshot.version,
                    'next_version': snapshot.version}
        plan = self.planner.request({'task': 'plan_navigation_changes', **deepcopy(context)})
        apply_plan(snapshot, plan)
        _check_visible_plan(plan, context)
        if not plan['operations']:
            return {'status': 'no_changes', 'previous_version': snapshot.version,
                    'next_version': snapshot.version, 'plan': deepcopy(plan)}
        review_payload = {'task': 'review_navigation_changes', **deepcopy(context), 'plan': deepcopy(plan)}
        try:
            check_maintenance_budget(review_payload, self.max_chars)
        except SourcePackBlocked as error:
            return {'status': 'blocked', 'reason': str(error), 'previous_version': snapshot.version,
                    'next_version': snapshot.version, 'plan': deepcopy(plan)}
        review = self.reviewer.request(review_payload)
        if (not isinstance(review, dict) or set(review) != {'approved', 'reason'}
                or type(review['approved']) is not bool):
            raise ValueError('Review must contain exactly an approval boolean and reason')
        _text(review['reason'], 'Review reason')
        version = self.repository.publish(snapshot, plan, review,
            identity_constraints=self.identity_constraints,
            source_proof=context['source_pack_digest'], source_pack=context['source_pack'],
            source_resolver=self.source_resolver) if review['approved'] else snapshot.version
        return {'status': 'approved' if review['approved'] else 'rejected',
                'previous_version': snapshot.version, 'next_version': version,
                'plan': deepcopy(plan), 'review': deepcopy(review)}


def maintenance_context(snapshot, observations):
    """Supply a complete change neighborhood without sending unrelated corpus L1.

    Only flagged current nodes, their immediate neighbors, and structural
    dependents can be replaced. All their incident edges/hardlinks are supplied;
    additional endpoints and structural participants are read-only context.
    Applying the result still validates against the complete pinned snapshot.
    """
    document = snapshot.navigation_document()
    nodes = {row['id']: row for row in document['index_nodes']}
    edges = {row['id']: row for row in document['exploration_edges']}
    flagged = [row for row in observations if row.get('questionable_edges') or row.get('node_proposals')]
    roots = set()
    for observation in flagged:
        identifier = observation.get('node_id')
        if identifier not in nodes:
            raise ValueError('A maintenance observation refers to an absent abstract node')
        roots.add(identifier)
        for issue in observation.get('questionable_edges', []):
            edge = edges.get(issue.get('edge_id'))
            if edge is None:
                raise ValueError('A questionable edge is absent from the pinned navigation')
            roots.update((edge['source_id'], edge['target_id']))
        for suggestion in observation.get('node_proposals', []):
            if suggestion.get('node_id') is not None:
                identifier = suggestion['node_id']
                if identifier not in nodes:
                    raise ValueError('A node observation refers to an absent abstract node')
                roots.add(identifier)
    mutable = set(roots)
    for edge in edges.values():
        if edge['source_id'] in roots or edge['target_id'] in roots:
            mutable.update((edge['source_id'], edge['target_id']))
    structures = {}
    for identifier, row in nodes.items():
        structure = _node(row).structure
        if structure is not None:
            structures[identifier] = structure
    # A replacement may invalidate parent relation references. Every affected
    # parent (and its parents) must be visible and explicitly replaceable.
    while True:
        parents = {identifier for identifier, structure in structures.items()
                   if any(row['node_id'] in mutable for row in structure['participants'])}
        if parents <= mutable:
            break
        mutable.update(parents)
    selected_edges = [row for row in edges.values()
                      if row['source_id'] in mutable or row['target_id'] in mutable]
    selected_links = [row for row in document['hardlinks'] if row['abstract_id'] in mutable]
    visible = set(mutable)
    for edge in selected_edges:
        visible.update((edge['source_id'], edge['target_id']))
    while True:
        participants = {row['node_id'] for identifier in visible if identifier in structures
                        for row in structures[identifier]['participants']}
        if participants <= visible:
            break
        visible.update(participants)
    navigation = {'index_nodes': [nodes[key] for key in sorted(visible)],
                  'exploration_edges': selected_edges, 'hardlinks': selected_links}
    history = [row for row in snapshot.processed_history()
               if (set(row['source_ids']) | set(row['result_ids'])) & visible]
    return {'navigation_version': snapshot.version, 'base_version': snapshot.base_version,
            'navigation': navigation,
            'navigation_is_partial': any(len(navigation[key]) != len(document[key]) for key in L1_TABLES),
            'navigation_totals': {key: len(value) for key, value in document.items()},
            'mutable_node_ids': sorted(mutable), 'observations': deepcopy(flagged),
            'processed_history': history}


class SourcePackBlocked(ValueError):
    """A semantic decision cannot be made from the entire available source scope."""


def check_maintenance_budget(payload, max_chars):
    if type(max_chars) is not int or max_chars <= 0:
        raise ValueError('Maintenance max_chars must be a positive integer')
    # Include both fixed instructions and the complete output schema in this
    # conservative allowance. Never trim a source span to fit a model request.
    size = len(_json(payload)) + len(PLAN_PROMPT) + len(REVIEW_PROMPT) + len(_json(plan_schema()))
    if size > max_chars:
        raise SourcePackBlocked(f'Complete maintenance source scope exceeds budget ({size}>{max_chars}); '
                                'a separately reviewed smaller issue is required')
    return size


def _catalog_source(snapshot, table, identifier):
    path = getattr(snapshot, 'path', None)
    if path is None or str(path) == ':memory:':
        return None
    catalog = Path(path).parent / 'catalog.sqlite'
    if not catalog.is_file():
        return None
    with sqlite3.connect(catalog.resolve().as_uri() + '?mode=ro', uri=True) as db:
        row = db.execute('SELECT r.block,r.original_id,b.metadata_json FROM row_ids r '
                         'JOIN blocks b USING(block) WHERE r.table_name=? AND r.global_id=?',
                         (table, identifier)).fetchone()
    if row is None:
        raise SourcePackBlocked('A published target is missing its source catalog locator')
    metadata = json.loads(row[2])
    citations = metadata.get('citations', {}).get(row[1], [])
    if not isinstance(citations, list) or not citations:
        raise SourcePackBlocked('A published target has no original source citations')
    inventory = [item for item in metadata.get('inventory', []) if item.get('id') == row[1]]
    return {'locator': {'block': row[0], 'original_id': row[1], 'global_id': identifier,
                        'source': metadata.get('source')},
            'inventory': inventory, 'citations': deepcopy(citations)}


def _source_record(snapshot, table, record, source_resolver):
    supplied = (source_resolver(snapshot, table, record.id) if source_resolver is not None
                else _catalog_source(snapshot, table, record.id))
    if supplied is not None:
        if not isinstance(supplied, dict) or not supplied.get('locator'):
            raise SourcePackBlocked('The source resolver must supply an explicit original locator')
        # Copy the resolver's original speaker/text/citation fields without
        # synthesizing a speaker or paraphrasing its content.
        result = deepcopy(supplied)
        def has_speaker(value):
            if isinstance(value, dict):
                return any(('speaker' in key.lower() and bool(item)) or has_speaker(item)
                           for key, item in value.items())
            return isinstance(value, list) and any(has_speaker(item) for item in value)
        result.setdefault('speaker_status', 'provided_in_original_metadata' if has_speaker(result) else 'unknown')
        return result
    if table == 'episodes':
        if not record.source.strip() or not record.source_text.strip():
            raise SourcePackBlocked('Original Episode text and source locator are required')
        return {'locator': {'source': record.source, 'episode_id': record.id},
                'citations': [], 'speaker_status': 'unknown',
                'reason': 'Native source supplied no separate speaker metadata'}
    return {'locator': {'source': record.source, 'concept_id': record.id}, 'citations': [],
            'speaker_status': 'unknown'}


def _source_scope_view(snapshot, allowed_scopes):
    if allowed_scopes is None:
        return snapshot
    if (not isinstance(allowed_scopes, (list, tuple))
            or any(not isinstance(value, str) for value in allowed_scopes)
            or len(allowed_scopes) != len(set(allowed_scopes))):
        raise SourcePackBlocked('Maintenance source scopes must be an explicit unique array')
    from .scope import ScopedStore
    path = getattr(snapshot, 'path', None)
    catalog = None if path is None or str(path) == ':memory:' else Path(path).parent / 'catalog.sqlite'
    if catalog is not None and catalog.is_file():
        with sqlite3.connect(catalog.resolve().as_uri() + '?mode=ro', uri=True) as db:
            scoped = ScopedStore(snapshot, allowed_scopes, catalog=db)
    else:
        scoped = ScopedStore(snapshot, allowed_scopes)
    document = {key: [asdict(row) for row in getattr(scoped, key)()] for key in L1_TABLES}
    view = NavigationSnapshot(scoped, snapshot.version, snapshot.base_version, document,
        snapshot.processed_history(), content_digest=snapshot.content_digest, repository_id=snapshot.repository_id)
    view._unrestricted_source_snapshot = snapshot
    return view


def maintenance_source_context(snapshot, observations, *, source_resolver=None, max_chars=160_000,
                               allowed_scopes=None):
    """Complete affected L1 plus source-bound L2 context, or an explicit block.

    All associations incident to a target Concept and all associations of its
    resulting Episodes are supplied. The latter Concepts do not recursively
    expand to unrelated Episodes. This boundary is explicit in the pack. It
    preserves each affected target's complete available evidence without
    expanding the whole connected corpus or silently cropping a common person.
    """
    full_snapshot = snapshot
    snapshot = _source_scope_view(snapshot, allowed_scopes)
    context = maintenance_context(snapshot, observations)
    if allowed_scopes is not None:
        context['navigation_is_partial'] = True
        context['navigation_totals'] = {key: len(getattr(full_snapshot, key)()) for key in L1_TABLES}
    check_maintenance_budget(context, max_chars)
    targets = context['navigation']['hardlinks']
    if not targets and not any(row.get('source_finding') for row in context['observations']):
        raise SourcePackBlocked('Affected navigation has no source-bound second-layer target')
    concept_ids = {row['target_id'] for row in targets if row['target_kind'] == 'concept'}
    episode_ids = {row['target_id'] for row in targets if row['target_kind'] == 'episode'}
    # A source-free mutable node cannot borrow an unrelated neighbor's source
    # to justify its own semantic change.
    source_nodes = {row['abstract_id'] for row in targets}
    unsupported = set(context['mutable_node_ids']) - source_nodes
    # Nodes incident to source-bound neighbors can be inspected as navigation
    # hypotheses, but the pack explicitly identifies their absent direct proof.
    associations = tuple(snapshot.associations())
    if concept_ids - {row.concept_id for row in associations}:
        raise SourcePackBlocked('An affected target Concept has no original Episode association')
    finding_targets = set()
    for observation in context['observations']:
        finding = observation.get('source_finding') or {}
        for identifier in set(finding.get('evidence_ids', [])) | set(finding.get('episode_ids', [])):
            try:
                snapshot.get_episode(identifier)
                episode_ids.add(identifier)
                finding_targets.add(('episode', identifier))
            except KeyError:
                try:
                    snapshot.get_concept(identifier)
                    concept_ids.add(identifier)
                    finding_targets.add(('concept', identifier))
                except KeyError as error:
                    raise SourcePackBlocked('A source finding references absent L2 evidence') from error
    episode_ids.update(row.episode_id for row in associations if row.concept_id in concept_ids)
    if allowed_scopes is not None:
        visible_associations = {row.id for row in associations}
        if any(row.id not in visible_associations and
               (row.concept_id in concept_ids or row.episode_id in episode_ids)
               for row in full_snapshot.associations()):
            raise SourcePackBlocked('Complete affected source scope exceeds the request authorization; '
                                    'no forbidden source was supplied to a model')
    selected = [row for row in associations if row.episode_id in episode_ids]
    concept_ids.update(row.concept_id for row in selected)
    if not episode_ids:
        raise SourcePackBlocked('Affected target Concepts have no Episode with original source text')
    concepts, episodes, association_rows = [], [], []
    used = check_maintenance_budget(context, max_chars)
    def append_complete(collection, value):
        nonlocal used
        used += len(_json(value)) + 1
        if used > max_chars:
            raise SourcePackBlocked('Complete maintenance source scope exceeds budget; '
                                    'no source text or associations were truncated')
        collection.append(value)
    for record in sorted(selected, key=lambda value: value.id):
        append_complete(association_rows, asdict(record))
    for identifier in sorted(concept_ids):
        record = snapshot.get_concept(identifier)
        append_complete(concepts, {'record': asdict(record),
                         'provenance': _source_record(snapshot, 'concepts', record, source_resolver)})
    for identifier in sorted(episode_ids):
        record = snapshot.get_episode(identifier)
        if not record.source.strip() or not record.source_text.strip():
            raise SourcePackBlocked('Original Episode text and source locator are required')
        append_complete(episodes, {'record': asdict(record),
                         'provenance': _source_record(snapshot, 'episodes', record, source_resolver)})
    pack = {'base_version': snapshot.base_version, 'navigation_version': snapshot.version,
            'allowed_scopes': None if allowed_scopes is None else sorted(allowed_scopes),
            'scope': 'All target-Concept Episodes, and complete associations/Concepts within those Episodes; '
                     'context-only Concepts do not expand recursively to other Episodes',
            'target_pairs': [list(pair) for pair in sorted({(row['target_kind'], row['target_id']) for row in targets})],
            'source_finding_targets': [list(pair) for pair in sorted(finding_targets)],
            'nodes_without_direct_hardlinks': sorted(unsupported),
            'concepts': concepts, 'episodes': episodes,
            'associations': association_rows}
    context.update(source_pack=pack, source_pack_digest=_digest(pack))
    check_maintenance_budget({'task': 'plan_navigation_changes', **context}, max_chars)
    return context


def validate_current_source_pack(snapshot, pack, *, source_resolver=None):
    """Recheck current raw records/locators at publication CAS, never trust cache alone."""
    guard = getattr(snapshot, 'assert_unchanged', None)
    if guard is not None:
        guard()
    view = _source_scope_view(snapshot, pack.get('allowed_scopes'))
    try:
        concepts = {row['record']['id']: row for row in pack['concepts']}
        episodes = {row['record']['id']: row for row in pack['episodes']}
        if len(concepts) != len(pack['concepts']) or len(episodes) != len(pack['episodes']):
            raise SourcePackBlocked('Reviewed source pack contains duplicate source records')
        for table, records, getter in [('concepts', concepts, view.get_concept),
                                       ('episodes', episodes, view.get_episode)]:
            for identifier, original in records.items():
                current = getter(identifier)
                if (asdict(current) != original['record']
                        or _source_record(view, table, current, source_resolver) != original['provenance']):
                    raise SourcePackBlocked('Reviewed source pack original record or source locator changed')
        pairs = {tuple(row) for row in pack['target_pairs']}
        if not pairs <= {(row.target_kind, row.target_id) for row in view.hardlinks()}:
            raise SourcePackBlocked('Reviewed source target is no longer authorized by current navigation')
        seeds = pairs | {tuple(row) for row in pack.get('source_finding_targets', [])}
        target_concepts = {key for kind, key in seeds if kind == 'concept'}
        target_episodes = {key for kind, key in seeds if kind == 'episode'}
        associations = tuple(view.associations())
        target_episodes.update(row.episode_id for row in associations if row.concept_id in target_concepts)
        directly_affected_concepts = set(target_concepts)
        selected = [asdict(row) for row in associations if row.episode_id in target_episodes]
        target_concepts.update(row['concept_id'] for row in selected)
        if (set(concepts) != target_concepts or set(episodes) != target_episodes
                or sorted(pack['associations'], key=lambda row: row['id']) != sorted(selected, key=lambda row: row['id'])):
            raise SourcePackBlocked('Reviewed source pack Association/Concept/Episode scope changed')
        if pack.get('allowed_scopes') is not None:
            visible = {row['id'] for row in selected}
            if any(row.id not in visible and
                   (row.concept_id in directly_affected_concepts or row.episode_id in target_episodes)
                   for row in snapshot.associations()):
                raise SourcePackBlocked('Complete reviewed source scope now exceeds authorization')
    except (KeyError, TypeError) as error:
        raise SourcePackBlocked('Reviewed original source is absent or outside its authorized scope') from error
    if guard is not None:
        guard()


def _check_visible_plan(plan, context):
    if not isinstance(plan, dict) or not isinstance(plan.get('operations'), list):
        raise ValueError('Invalid navigation change plan')
    mutable = set(context['mutable_node_ids'])
    visible = {row['id'] for row in context['navigation']['index_nodes']}
    visible_edges = {row['id'] for row in context['navigation']['exploration_edges']}
    visible_links = {row['id'] for row in context['navigation']['hardlinks']}
    visible_targets = {(row['target_kind'], row['target_id'])
                       for row in context['navigation']['hardlinks']}
    created = set()
    for operation in plan['operations']:
        if not isinstance(operation, dict):
            raise ValueError('Invalid navigation change operation')
        if not set(operation.get('source_ids', [])) <= mutable | created:
            raise ValueError('A change plan cannot replace nodes outside its reviewed change neighborhood')
        if not set(operation.get('remove_edge_ids', [])) <= visible_edges:
            raise ValueError('A change plan cannot remove edges outside its reviewed change neighborhood')
        if not set(operation.get('remove_hardlink_ids', [])) <= visible_links:
            raise ValueError('A change plan cannot remove hardlinks outside its reviewed change neighborhood')
        created.update(row['id'] for row in operation.get('nodes', []))
        for edge in operation.get('edges', []):
            if not {edge['source_id'], edge['target_id']} <= visible | created:
                raise ValueError('Replacement edges must refer to nodes visible to the reviewer')
        for node in operation.get('nodes', []):
            structure = _node(node).structure
            if structure and any(row['node_id'] not in visible | created for row in structure['participants']):
                raise ValueError('Structural participants must be visible to the reviewer')
        for link in operation.get('hardlinks', []):
            if link['abstract_id'] not in visible | created:
                raise ValueError('Hardlink source nodes must be visible to the reviewer')
            if (link['target_kind'], link['target_id']) not in visible_targets:
                raise ValueError('Hardlink targets must already be supplied to the reviewer; hidden L2 targets are forbidden')
        visible_edges.update(row['id'] for row in operation.get('edges', []))
        visible_links.update(row['id'] for row in operation.get('hardlinks', []))


def _object(properties):
    return {'type': 'object', 'additionalProperties': False, 'properties': properties,
            'required': list(properties)}


def plan_schema():
    text = {'type': 'string'}
    ids = {'type': 'array', 'items': text}
    node = _object({name: text for name in ('id', 'label', 'kind', 'description', 'scope', 'source')})
    structured = _object({**{name: text for name in ('id', 'label', 'kind', 'description', 'scope', 'source')},
                          'direction': {'type': 'string', 'enum': ['directed', 'undirected']},
                          'participants': {'type': 'array', 'items': _object({'node_id': text, 'role': text})}})
    edge = _object({**{name: text for name in ('id', 'source_id', 'target_id', 'relation', 'source', 'status')},
                    'weight': {'type': 'number'}, 'confidence': {'type': 'number'}})
    link = _object({name: text for name in ('id', 'abstract_id', 'target_kind', 'target_id')})
    operation = _object({'operation': {'type': 'string', 'enum': list(OPERATIONS)},
        'source_ids': ids, 'nodes': {'type': 'array', 'items': {'anyOf': [node, structured]}},
        'remove_edge_ids': ids, 'edges': {'type': 'array', 'items': edge},
        'remove_hardlink_ids': ids, 'hardlinks': {'type': 'array', 'items': link}, 'reason': text})
    return _object({'operations': {'type': 'array', 'items': operation}, 'reason': text})


class ConfiguredModel:
    """Text-only provider adapter for an explicit configured model purpose.

    Custom tasks pass an actual JSON schema in ``_output_schema`` (or register
    one in ``schemas``); it is removed from DATA before the transport call.
    Credentials stay in the validated private config and never in DATA.
    """
    accounts_wire_calls = True
    def __init__(self, config_path, purpose, artifact_root, *, schemas=None, request_max_chars=200_000,
                 token_budget=None, tokenizer=None, training_receipts=None):
        from packages.plugins.memory.src.tei_memory.model_config import exploration_purpose, load_model_config, PURPOSES
        if purpose not in PURPOSES:
            raise ValueError('Unknown configured model purpose')
        self._config = load_model_config(config_path)
        if purpose not in self._config['purposes']:
            raise ValueError(f'Model purpose {purpose} is not configured; fallback is forbidden')
        if not self._config['purposes'][purpose]['enabled']:
            raise ValueError(f'Model purpose {purpose} is disabled; fallback is forbidden')
        self._exploration_purpose = exploration_purpose(self._config)
        self.purpose, self.artifact_root = purpose, Path(artifact_root)
        self.training_receipts = Path(training_receipts) if training_receipts is not None else None
        self.schemas = dict(schemas or {})
        if type(request_max_chars) is not int or request_max_chars <= 0:
            raise ValueError('request_max_chars must be a positive integer')
        self.request_max_chars = request_max_chars
        self.token_budget, self.tokenizer = token_budget, tokenizer
        if token_budget is not None or tokenizer is not None:
            self.validate_budget_support()

    def validate_budget_support(self):
        """Fail before tasks/artifacts when the selected backend cannot enforce a cap."""
        from packages.plugins.memory.src.tei_memory.model_config import CLI_PROVIDERS
        from .token_budget import ModelTokenizer, TokenBudget, TokenBudgetError
        settings = self._config['purposes'][self.purpose]
        provider = next(row for row in self._config['provider'] if row['name'] == settings['provider'])
        if not isinstance(self.token_budget, TokenBudget):
            raise TokenBudgetError('Strict model tasks require an explicit TokenBudget')
        if not isinstance(self.tokenizer, ModelTokenizer) or self.tokenizer.model != settings['model']:
            raise TokenBudgetError('Tokenizer must be explicitly bound to the configured model')
        if (provider['type'] != 'openai_compatible'
                and not (provider['type'] in CLI_PROVIDERS and self.token_budget.mode == 'visible_context')):
            raise TokenBudgetError('This backend cannot enforce a completion-token cap including reasoning; '
                                   'strict token-budget tasks require a compatible API provider')
        return True

    def bounded(self, *, tokenizer, budget=None):
        """Create a separate bounded adapter without mutating existing runtime settings."""
        from copy import copy
        from .token_budget import TokenBudget
        result = copy(self)
        result.token_budget, result.tokenizer = budget or TokenBudget(), tokenizer
        result.validate_budget_support()
        return result

    def request_bounded(self, payload, *, tokenizer, budget):
        return self.bounded(tokenizer=tokenizer, budget=budget).request(payload)

    def __call__(self, payload):
        return self.request(payload)

    def request(self, payload):
        data = deepcopy(payload)
        task = data.get('task')
        if (not isinstance(task, str) or not task or not task.isascii()
                or any(not (char.isalnum() or char in '_-') for char in task)):
            raise ValueError('Model task must be a simple task name')
        schema = data.pop('_output_schema', None)
        prompt = data.pop('_system_prompt', None)
        seed_pairs = False
        if task == 'plan_navigation_changes':
            if self.purpose != 'main_extraction':
                raise ValueError('Navigation planning must use configured main_extraction')
            schema, prompt = plan_schema(), PLAN_PROMPT
        elif task == 'review_navigation_changes':
            schema = _object({'approved': {'type': 'boolean'}, 'reason': {'type': 'string'}})
            prompt = REVIEW_PROMPT
            if self.purpose != 'main_review':
                raise ValueError('Navigation approval must use configured main_review')
        elif task == 'explore_two_layer_memory':
            if self.purpose != self._exploration_purpose:
                raise ValueError(f'Node exploration must use configured {self._exploration_purpose}')
            from .policies import EXPLORATION_PROMPT, exploration_schema
            schema = exploration_schema(data.get('current_node'), data.get('neighbors'))
            prompt = EXPLORATION_PROMPT
        elif task == 'review_reusable_explanation':
            if self.purpose != 'main_review':
                raise ValueError('Explanation approval must use configured main_review')
            schema = _object({'decisions': {'type': 'array', 'items': _object({
                'candidate_id': {'type': 'string'}, 'reusable': {'type': 'boolean'},
                'reason': {'type': 'string'}})}})
            prompt = ('Independently decide whether each supplied non-action, non-entity Concept group '
                      'is a reusable explanation pattern, rather than merely a frequent concrete fact. '
                      'Each context_batch is a subset of that original candidate\'s source contexts. '
                      'Decide independently from each received batch; the program approves the overall '
                      'candidate only when every context batch approves. Review every supplied candidate '
                      'exactly once and preserve its candidate_id unchanged. Use only supplied source-bound '
                      'Concepts. Do not generate or change second-layer facts.')
        elif task == 'select_memory_seeds':
            if self.purpose != self._exploration_purpose:
                raise ValueError(f'Seed selection must use configured {self._exploration_purpose}')
            max_seeds = data.get('max_seeds')
            if type(max_seeds) is not int or max_seeds < 1:
                raise ValueError('Seed selection requires a positive integer max_seeds')
            visible = sorted(set(data.get('visible_node_ids', []))
                             | {row['id'] for row in data.get('index_nodes', [])}
                             | set(data.get('exact_name_seeds', {}))
                             | set(data.get('selected_seeds', {})))
            # Strict providers reject open-key objects. This wire representation
            # is converted to the controller's existing ID-to-strength mapping.
            identifier = {'type': 'string', 'enum': visible} if visible else {'type': 'string'}
            schema = _object({'seeds': {'type': 'array', 'maxItems': max_seeds, 'items': _object({
                'id': identifier, 'strength': {'type': 'number', 'minimum': 0, 'maximum': 1}})},
                'unknown': {'type': 'boolean'}, 'next_page': {'type': ['integer', 'null']},
                'proposals': {'type': 'array', 'maxItems': 0, 'items': _object({})}})
            prompt = ('Select only existing visible abstract node IDs relevant to the question, including '
                      'alternate names. IDs must come from visible_node_ids, the current or earlier supplied '
                      'pages, exact_name_seeds or selected_seeds. Strengths are between zero and one. '
                      'selected_seed_nodes and exact_name_seed_nodes supply complete L1 definitions of the '
                      'prior portfolio and exact-name matches, including IDs outside the current page. '
                      'Use these definitions to assess prior choices; they may still be rejected or replaced. '
                      'unknown=true requires no selected seeds. Choose next_page as an unvisited page number '
                      'within page_count, or null to stop. Return the complete current seed portfolio replacing '
                      'selected_seeds, within max_seeds. You may drop prior weaker IDs to select better visible '
                      'IDs; selection is not append-only. Treat visible context as navigation hints, not stored evidence. '
                      'Never generate second-layer facts. For this transport output seeds '
                      'as an array of objects with id and strength, even if DATA describes the controller '
                      'mapping representation. Empty seeds are allowed. Return an empty proposals array; '
                      'seed selection does not inspect second-layer evidence.')
            seed_pairs = True
        if schema is None:
            schema = self.schemas.get(task)
            if callable(schema):
                schema = schema(data)
        if schema is None:
            raise ValueError('Configured model task requires an explicit output JSON schema')
        prompt = prompt or 'Use only supplied navigation data. Return exactly the requested JSON contract.'
        if len(_json({'instructions': prompt, 'data': data})) > self.request_max_chars:
            if task == 'explore_two_layer_memory':
                return self._batched_exploration(data)
            if self.token_budget is not None:
                from .token_budget import TokenBudgetError
                raise TokenBudgetError('Complete model task exceeds the transport size guard; nothing was truncated')
            raise ValueError('Navigation model request exceeds request_max_chars; nothing was truncated')
        output = self._call(task, prompt, data, schema)
        if task == 'explore_two_layer_memory':
            return ModelDecision(output, node_decisions=1, edge_context_batches=0,
                                 neighbor_records=len(data.get('neighbors', [])))
        if seed_pairs:
            output = deepcopy(output)
            pairs = output.get('seeds')
            if (not isinstance(pairs, list) or any(not isinstance(row, dict)
                    or set(row) != {'id', 'strength'} for row in pairs)):
                raise ValueError('Seed transport requires id/strength pairs')
            identifiers = [row['id'] for row in pairs]
            if len(set(identifiers)) != len(identifiers):
                raise ValueError('Seed transport contains duplicate IDs')
            output['seeds'] = {row['id']: row['strength'] for row in pairs}
        return output

    def _call(self, task, prompt, data, schema, *, workdir=None):
        from packages.plugins.memory.src.tei_memory.model_config import CLI_PROVIDERS, run_stage
        logical_prompt, logical_data, logical_schema = prompt, deepcopy(data), deepcopy(schema)
        reference_map = None
        if self.token_budget is not None:
            from .wire_references import encode_request
            data, schema, reference_map = encode_request(data, schema)
            prompt += (' Use supplied @r and @h references exactly as opaque local IDs or hashes. '
                       'Never invent reserved reference aliases; use ordinary new IDs for proposed records.')
        settings = self._config['purposes'][self.purpose]
        provider = next(row for row in self._config['provider'] if row['name'] == settings['provider'])
        if self.token_budget is not None and provider['type'] in CLI_PROVIDERS:
            prompt += (f'\nKeep the complete final JSON within {self.token_budget.output_tokens} tokens. '
                       'Use concise text; preserve every required field and complete evidence.')
        if len(_json({'instructions': prompt, 'data': data})) > self.request_max_chars:
            if self.token_budget is not None:
                from .token_budget import TokenBudgetError
                raise TokenBudgetError('Complete model task exceeds the transport size guard; nothing was truncated')
            raise ValueError('Navigation model request exceeds request_max_chars; nothing was truncated')
        config = deepcopy(self._config)
        # Reuse the existing validated purpose router without changing import stages.
        config['stages']['review']['purpose'] = self.purpose
        token_audit = None
        if self.token_budget is not None:
            self.validate_budget_support()
            settings = config['purposes'][self.purpose]
            token_audit = self.token_budget.check_request(
                prompt, data, schema, model=settings['model'], reasoning_effort=settings['reasoning'],
                tokenizer=self.tokenizer, provider_type=provider['type'])
            # The new growth path preserves each failed result. Retrying a
            # rejected/unknown outcome requires explicit review, never a reroll.
            settings['max_retries'] = 0
        self.artifact_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.artifact_root.chmod(0o700)
        task_root = self.artifact_root / task
        task_root.mkdir(mode=0o700, exist_ok=True)
        task_root.chmod(0o700)
        from .execution import get_current_execution
        execution = get_current_execution()
        directory = Path(workdir) if workdir is not None else task_root / uuid4().hex
        kwargs = dict(stage='review', model_config=config, workdir=directory,
                      system_prompt=prompt, data=data, schema=schema)
        if token_audit is not None and provider['type'] == 'openai_compatible':
            kwargs.update(max_output_tokens=self.token_budget.output_tokens,
                          max_input_tokens=self.token_budget.input_tokens)
        if execution is None:
            result = run_stage(**kwargs)
        else:
            settings = config['purposes'][self.purpose]
            settings['timeout'] = min(settings['timeout'], max(.01, execution.remaining_seconds()))
            kwargs['cancel_event'] = execution.cancel_event
            def receipt():
                try:
                    report = json.loads((directory / 'run_report.json').read_bytes())
                except (OSError, ValueError):
                    return None
                total = 0
                for number, attempt in enumerate(report.get('attempts', []), 1):
                    measured = attempt.get('output_characters_received')
                    if type(measured) is int and measured >= 0:
                        total += measured
                        continue
                    folder = directory / f'attempt-{number:03d}'
                    candidates = [folder / 'last_message.json', folder / 'response.txt', folder / 'events.jsonl']
                    response = next((path for path in candidates if path.is_file()), None)
                    if response is not None:
                        # Count Unicode text in bounded chunks, including raw
                        # invalid replies and a partial CLI event stream when
                        # no final assistant message was received.
                        with response.open(encoding='utf-8', errors='replace') as stream:
                            for chunk in iter(lambda: stream.read(65536), ''):
                                total += len(chunk)
                    elif isinstance(attempt.get('output'), (dict, list, str, int, float, bool)):
                        total += len(_json(attempt['output']))
                report['output_characters_received'] = total
                return report
            result = execution.call_wire(lambda: run_stage(**kwargs),
                {'task': task, 'prompt': prompt, 'data': data, 'schema': schema}, purpose=self.purpose,
                maximum_attempts=settings['max_retries'] + 1, report=receipt)
        if token_audit is not None:
            token_audit['output_tokens'] = self.token_budget.check_output(result['output'], tokenizer=self.tokenizer)
            # Only safe accounting metadata is written; provider credentials
            # remain in the private configuration and transport sanitizer.
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            from packages.plugins.memory.src.tei_memory.codex_cli import _write, _dump
            _write(directory / 'token_budget.json', _dump(token_audit) + '\n')
        wire_output = result['output']
        wire_receipt = None
        if reference_map is not None:
            from .wire_references import decode_output
            from packages.plugins.memory.src.tei_memory.codex_cli import _validate
            from packages.plugins.memory.src.tei_memory.model_config import public_config
            from .model_journal import atomic_json, digest
            result['output'] = decode_output(wire_output, reference_map)
            _validate(result['output'], logical_schema, logical_schema)
            settings = self._config['purposes'][self.purpose]
            wire_receipt = {'format': 'sennmem-model-task-wire-v1', 'task': task,
                'logical': {'prompt': logical_prompt, 'data': logical_data,
                            'schema': logical_schema, 'output': result['output']},
                'wire': {'prompt': prompt, 'data': data, 'schema': schema, 'output': wire_output},
                'reference_map': reference_map,
                'model': {'purpose': self.purpose, 'model': settings['model'],
                    'reasoning': settings['reasoning'], 'provider': settings['provider'],
                    'public_config_sha256': digest(public_config(self._config))},
                'logical_request_sha256': digest({'task': task, 'prompt': logical_prompt,
                                                 'data': logical_data, 'schema': logical_schema})}
            if getattr(execution, 'training_provenance', None) is not None:
                wire_receipt['provenance'] = deepcopy(execution.training_provenance)
            wire_receipt['receipt_sha256'] = digest(wire_receipt)
            atomic_json(directory / 'model_task_receipt.json', wire_receipt)
        provenance = getattr(execution, 'training_provenance', None)
        if (self.training_receipts is not None and provenance is not None and task in {
                'select_memory_directories', 'select_memory_entries', 'select_memory_navigation_entries',
                'explore_two_layer_memory', 'assess_exploration_frontier'}):
            # Local task examples are not semantic gold. Collection failure
            # must not alter an otherwise validated navigation decision.
            try:
                from .training_data import record_validated_call
                settings = config['purposes'][self.purpose]
                record_validated_call(self.training_receipts, task=task,
                    payload={'_system_prompt': logical_prompt, **logical_data}, output=result['output'], schema=logical_schema,
                    model=wire_receipt['model'] if wire_receipt is not None else {'purpose': self.purpose, 'model': settings['model'],
                           'reasoning': settings['reasoning'], 'provider': settings['provider']},
                    provenance=provenance, validation='schema_valid', wire_receipt=wire_receipt)
            except (OSError, ValueError, KeyError) as error:
                from packages.plugins.memory.src.tei_memory.log import event
                event('training.capture_failed', task=task, error_type=type(error).__name__)
        return result['output']

    def _batched_exploration(self, data):
        """Acquire complete edge contexts, then decide the current node once.

        Chunk calls cannot return membership. Their neighbor/edge/node audit
        arrays are mechanically combined with the one final node decision;
        that boolean has no effect on any of the combined audit arrays.
        """
        from .policies import EXPLORATION_PROMPT, exploration_schema
        neighbors = data.get('neighbors')
        if not isinstance(neighbors, list) or not neighbors:
            raise ValueError('The indivisible node/context exceeds request_max_chars; nothing was truncated')
        chunk_prompt = (
            'Acquire one complete fragment of the exploration frontier for the supplied current node and '
            'inherited goal context. Order visible neighboring node IDs worth exploring. Identify questionable '
            'visible exploration edges with reasons. Report abstract-node concerns as operation, node_id '
            'and reason: use add with null for a missing abstraction, or delete with a visible node ID '
            'for possible removal. These labels are advisory observations, never executable changes; '
            'do not provide graph records or merge/split instructions. All three arrays may be empty. '
            'Return exactly worth_exploring, questionable_edges and node_proposals, with no top-level reason. '
            'Return no goal-membership decision; a separate '
            'single node decision owns that task. Use only current-node and supplied neighbor records, '
            'with no hardlink or L2 access. Navigation records preserve original semantic edge direction; '
            'a reverse walk does not assert reverse causation. A structural_binding is a navigable role '
            'reference, not a semantic exploration edge. Assess only original semantic edge IDs in '
            'questionable_edges; suggest changes to a binding through node_proposals for its visible owner '
            'relation. Prior reviewed merge/split marks are advisory and never prohibit changes.'
        )
        final_prompt = (EXPLORATION_PROMPT + ' This is the single current-node decision. Complete frontier '
                        'context acquisition is performed separately. No neighbor records are supplied to this '
                        'call, so its worth_exploring and questionable_edges arrays are empty. Node proposals '
                        'may concern a missing abstraction or the current node. The program preserves the independent '
                        'frontier audit arrays from the context acquisition calls.')
        final_data = {key: deepcopy(value) for key, value in data.items()
                      if key not in ('instruction', 'output_contract', 'neighbors')}
        final_data['neighbors'] = []
        final_data['frontier_context_mode'] = 'complete_separate_batches'
        if len(_json({'instructions': final_prompt, 'data': final_data})) > self.request_max_chars:
            raise ValueError('The indivisible node/context exceeds request_max_chars; nothing was truncated')
        base = {key: deepcopy(value) for key, value in data.items()
                if key not in ('task', 'instruction', 'output_contract', 'neighbors')}
        base['task'] = 'assess_exploration_frontier'

        def chunk_payload(records, index, count, start):
            return {**deepcopy(base), 'neighbors': deepcopy(records),
                    'context_batch': {'index': index, 'count': count, 'record_start': start,
                                      'record_end': start + len(records)}}

        # Preflight every complete record and the final node decision before
        # making any paid call. The maximum-digit placeholders are conservative.
        groups, current, start = [], [], 0
        for record in neighbors:
            trial = chunk_payload([*current, record], len(neighbors), len(neighbors), start)
            if len(_json({'instructions': chunk_prompt, 'data': trial})) > self.request_max_chars:
                if not current:
                    raise ValueError('One indivisible neighbor exceeds request_max_chars; nothing was truncated')
                groups.append(current)
                start += len(current)
                current = [record]
                single = chunk_payload(current, len(neighbors), len(neighbors), start)
                if len(_json({'instructions': chunk_prompt, 'data': single})) > self.request_max_chars:
                    raise ValueError('One indivisible neighbor exceeds request_max_chars; nothing was truncated')
            else:
                current.append(record)
        if current:
            groups.append(current)
        root = self.artifact_root / 'exploration_batches' / uuid4().hex
        root.mkdir(mode=0o700, parents=True)
        root.parent.chmod(0o700)
        self.artifact_root.chmod(0o700)

        def save(name, value):
            with open(root / name, 'w', encoding='utf-8',
                      opener=lambda name, flags: os.open(name, flags, 0o600)) as stream:
                stream.write(_json(value) + '\n')

        manifest = {'status': 'in_progress', 'node_id': data['current_node']['id'],
                    'node_decisions': 0, 'edge_context_batches': len(groups),
                    'completed_edge_context_batches': 0, 'neighbor_records': len(neighbors), 'calls': []}
        save('request.json', data)
        save('manifest.json', manifest)
        responses, start = [], 0
        for index, group in enumerate(groups):
            payload = chunk_payload(group, index, len(groups), start)
            chunk_schema = exploration_schema(payload['current_node'], group, node_decision=False)
            directory = root / f'edge-context-{index:06d}'
            manifest['calls'].append({'kind': 'edge_context', 'workdir': str(directory / 'model'),
                                      'record_start': start, 'record_end': start + len(group)})
            save('manifest.json', manifest)
            try:
                value = self._call('assess_exploration_frontier', chunk_prompt, payload, chunk_schema,
                                   workdir=directory / 'model')
                save(f'edge-context-{index:06d}.json', value)
                _frontier_response(value, payload, node_decision=False)
            except Exception as error:
                manifest.update(status='failed', error_type=type(error).__name__)
                save('manifest.json', manifest)
                raise
            responses.append(value)
            manifest['completed_edge_context_batches'] += 1
            save('manifest.json', manifest)
            start += len(group)
        manifest['calls'].append({'kind': 'node_decision', 'workdir': str(root / 'node-decision' / 'model')})
        save('manifest.json', manifest)
        try:
            final = self._call('explore_two_layer_memory', final_prompt, final_data,
                               exploration_schema(final_data['current_node'], []),
                               workdir=root / 'node-decision' / 'model')
            save('node-decision.json', final)
            _frontier_response(final, final_data, node_decision=True)
        except Exception as error:
            manifest.update(status='failed', error_type=type(error).__name__)
            save('manifest.json', manifest)
            raise
        combined = {'matches_goal': final['matches_goal'], 'worth_exploring': [],
                    'questionable_edges': [], 'node_proposals': []}
        seen = {key: set() for key in ('worth_exploring', 'questionable_edges', 'node_proposals')}
        for value in [*responses, final]:
            for key in seen:
                for item in value[key]:
                    identity = item if key == 'worth_exploring' else item['edge_id'] if key == 'questionable_edges' else _json(item)
                    if identity not in seen[key]:
                        seen[key].add(identity)
                        combined[key].append(deepcopy(item))
        manifest.update(status='complete', node_decisions=1)
        save('manifest.json', manifest)
        save('decision.json', combined)
        return ModelDecision(combined, node_decisions=1, edge_context_batches=len(groups),
                             neighbor_records=len(neighbors), manifest_path=str(root / 'manifest.json'))


class ModelDecision(dict):
    """Exact explorer JSON fields with program-owned execution audit metadata."""
    def __init__(self, value, **metrics):
        super().__init__(value)
        self.execution_metrics = metrics


def _frontier_response(value, payload, *, node_decision):
    from .policies import validate_exploration_response
    return validate_exploration_response(value, payload, node_decision=node_decision)
