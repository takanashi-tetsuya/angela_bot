"""Durable navigation issues; query submission never invokes a model or L2 scan."""
from __future__ import annotations

from copy import deepcopy
import os
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from .maintenance import (MaintenanceService, PLAN_PROMPT, REVIEW_PROMPT, SourcePackBlocked,
    _check_visible_plan, _digest, _json, _text, apply_plan, check_maintenance_budget,
    maintenance_source_context, plan_schema)


STATUSES = ('pending', 'running', 'needs_review', 'rejected', 'published', 'blocked')


def _process_start(pid):
    try:
        # comm may contain whitespace or ')'. starttime is field22, after the
        # final ')' which ends comm. PID reuse is not a valid ownership proof.
        return Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[19]
    except (OSError, IndexError):
        return None


class PersistentMaintenanceQueue:
    def __init__(self, path):
        self.path = Path(path)
        expected = {
            'issues': {'id', 'base_version', 'navigation_version', 'status', 'observations_json',
                       'evidence_json', 'context_json', 'checks_json', 'outcome_json',
                       'owner_pid', 'owner_start', 'owner_token', 'updated'},
            'occurrences': {'issue_id', 'digest', 'metadata_json', 'observations_json'},
            'steps': {'issue_id', 'stage', 'request_digest', 'request_json', 'status', 'output_json', 'error_type'},
        }
        from .sidecar import validate_existing_sidecar, stamp_sidecar
        validate_existing_sidecar(self.path, expected)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path) as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS issues(
                    id TEXT PRIMARY KEY, base_version TEXT NOT NULL, navigation_version INTEGER NOT NULL,
                    status TEXT NOT NULL, observations_json TEXT NOT NULL, evidence_json TEXT NOT NULL,
                    context_json TEXT, checks_json TEXT NOT NULL, outcome_json TEXT,
                    owner_pid INTEGER, owner_start TEXT, owner_token TEXT, updated REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS occurrences(
                    issue_id TEXT NOT NULL REFERENCES issues(id), digest TEXT NOT NULL,
                    metadata_json TEXT NOT NULL, observations_json TEXT NOT NULL,
                    PRIMARY KEY(issue_id,digest));
                CREATE TABLE IF NOT EXISTS steps(
                    issue_id TEXT NOT NULL REFERENCES issues(id), stage TEXT NOT NULL,
                    request_digest TEXT NOT NULL, request_json TEXT NOT NULL, status TEXT NOT NULL,
                    output_json TEXT, error_type TEXT, PRIMARY KEY(issue_id,stage));
            ''')
        self.path.chmod(0o600)
        stamp_sidecar(self.path, expected)

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        return db

    def submit(self, snapshot, observations, request_metadata=None):
        """Deduplicate version + affected objects + immutable evidence references.

        Goal matches, branch paths, descriptions of an existing edge's problem,
        and request IDs never alter issue identity. Every occurrence remains
        available for later audit, including additional explanations.
        """
        if (not isinstance(observations, list)
                or (request_metadata is not None and not isinstance(request_metadata, dict))):
            raise ValueError('Maintenance observations and request metadata have invalid types')
        if type(snapshot.version) is not int or not isinstance(snapshot.base_version, str):
            raise ValueError('Queue submission requires a pinned navigation snapshot')
        metadata = deepcopy(request_metadata or {})
        _json(metadata)
        repository_id = getattr(snapshot, 'repository_id', None)
        _text(repository_id, 'Maintenance repository identity')
        scopes = metadata.get('allowed_scopes')
        visible_scopes = getattr(snapshot, 'scopes', None)
        if visible_scopes is not None and scopes is None:
            scopes = sorted(visible_scopes)
        if scopes is not None:
            if (not isinstance(scopes, (list, tuple))
                    or any(not isinstance(value, str) for value in scopes)
                    or len(scopes) != len(set(scopes))):
                raise ValueError('Maintenance allowed_scopes must be an explicit unique source-scope array')
            scopes = sorted(scopes)
        if visible_scopes is not None and not set(scopes) <= set(visible_scopes):
            raise ValueError('Maintenance metadata cannot broaden the request-visible source scope')
        prepared, link_cache = [], {}
        for observation in observations:
            if not isinstance(observation, dict):
                raise ValueError('A maintenance observation must be an object')
            questionable = observation.get('questionable_edges', [])
            proposals = observation.get('node_proposals', [])
            if not isinstance(questionable, list) or not isinstance(proposals, list):
                raise ValueError('Maintenance issue collections must be arrays')
            if not questionable and not proposals:
                continue
            root = observation.get('node_id')
            snapshot.get_index_node(root)
            # Read only the L1 links needed for these reported objects. Source
            # text and full graph/source-pack construction happen in the worker.
            for kind, item in [('edge', row) for row in questionable] + [('node', row) for row in proposals]:
                if not isinstance(item, dict):
                    raise ValueError('A maintenance issue must be an object')
                roots = {root}
                if kind == 'edge':
                    try:
                        edge = snapshot.get_exploration_edge(item.get('edge_id'))
                    except KeyError:
                        edge = None
                    if edge is None or root not in (edge.source_id, edge.target_id):
                        raise ValueError('Reported edge must be incident to the observed node')
                    roots.update((edge.source_id, edge.target_id))
                    objects = {'kind': kind, 'edge_id': edge.id,
                               'node_ids': sorted(roots)}
                else:
                    _text(item.get('reason'), 'Abstract-node concern reason')
                    if item.get('node_id') is not None:
                        snapshot.get_index_node(item['node_id'])
                        roots.add(item['node_id'])
                    objects = {'kind': kind, 'node_ids': sorted(roots), 'node_id': item.get('node_id')}
                finding = observation.get('source_finding')
                extra_evidence = []
                if finding is not None:
                    if (not isinstance(finding, dict) or not isinstance(finding.get('evidence_ids', []), list)
                            or not isinstance(finding.get('episode_ids', []), list)):
                        raise ValueError('Source finding must contain an evidence ID array')
                    extra_evidence = [*finding.get('evidence_ids', []), *finding.get('episode_ids', [])]
                    if any(not isinstance(value, str) or not value for value in extra_evidence):
                        raise ValueError('Source finding evidence IDs must be nonempty text')
                    for identifier in extra_evidence:
                        try:
                            snapshot.get_episode(identifier)
                        except KeyError:
                            try:
                                snapshot.get_concept(identifier)
                            except KeyError as error:
                                raise ValueError('Source finding is outside the request-visible source scope') from error
                for identifier in roots:
                    if identifier not in link_cache:
                        link_cache[identifier] = snapshot.hardlinks(identifier)
                evidence = sorted({(link.target_kind, link.target_id) for identifier in roots
                                   for link in link_cache[identifier]})
                identity = {'contract': 'sennmem-maintenance-issue-v2', 'base_version': snapshot.base_version,
                            'repository_id': repository_id, 'allowed_scopes': scopes,
                            'navigation_version': snapshot.version, 'navigation_content_digest': snapshot.content_digest,
                            'objects': objects, 'evidence': evidence, 'source_finding_evidence': sorted(set(extra_evidence))}
                issue_id = 'maintenance:' + _digest(identity)
                single = {'node_id': root, 'questionable_edges': [deepcopy(item)] if kind == 'edge' else [],
                          'node_proposals': [deepcopy(item)] if kind == 'node' else []}
                if finding is not None:
                    single['source_finding'] = deepcopy(finding)
                prepared.append((issue_id, identity, [single]))
        with self._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            for issue_id, identity, single in prepared:
                db.execute('INSERT OR IGNORE INTO issues VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (issue_id, snapshot.base_version, snapshot.version, 'pending', _json(single),
                     _json(identity), None, _json({}), None, None, None, None, time.time()))
                occurrence = _digest({'metadata': metadata, 'observations': single})
                db.execute('INSERT OR IGNORE INTO occurrences VALUES(?,?,?,?)',
                           (issue_id, occurrence, _json(metadata), _json(single)))
        return list(dict.fromkeys(row[0] for row in prepared))

    @staticmethod
    def _row(row):
        if row is None:
            return None
        result = dict(row)
        import json
        for key in ('observations', 'evidence', 'context', 'checks', 'outcome'):
            value = result.pop(key + '_json')
            result[key] = json.loads(value) if value is not None else None
        if (result['id'] != 'maintenance:' + _digest(result['evidence'])
                or result['evidence']['base_version'] != result['base_version']
                or result['evidence']['navigation_version'] != result['navigation_version']):
            raise ValueError('Maintenance issue identity/evidence digest mismatch')
        return result

    def get(self, issue_id):
        with self._connect() as db:
            row = db.execute('SELECT * FROM issues WHERE id=?', (issue_id,)).fetchone()
        if row is None:
            raise KeyError(issue_id)
        return self._row(row)

    def list_issues(self):
        with self._connect() as db:
            return [self._row(row) for row in db.execute('SELECT * FROM issues ORDER BY updated,id')]

    def completed_steps(self, issue_id):
        import json
        with self._connect() as db:
            return {row['stage']: json.loads(row['output_json']) for row in db.execute(
                "SELECT stage,output_json FROM steps WHERE issue_id=? AND status='completed'", (issue_id,))}

    def claim(self, *, repository_id=None, base_version=None):
        with self._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            for row in db.execute("SELECT * FROM issues WHERE status IN ('pending','running','needs_review') "
                                  'ORDER BY updated,id').fetchall():
                decoded = self._row(row)
                if (repository_id is not None and decoded['evidence'].get('repository_id') != repository_id
                        or base_version is not None and decoded['base_version'] != base_version):
                    continue
                if row['owner_pid'] is not None and _process_start(row['owner_pid']) == row['owner_start']:
                    continue
                interrupted = db.execute("SELECT 1 FROM steps WHERE issue_id=? AND status='started'",
                                         (row['id'],)).fetchone()
                if interrupted:
                    db.execute("UPDATE issues SET status='blocked',outcome_json=?,owner_pid=NULL,"
                               'owner_start=NULL,owner_token=NULL,updated=? WHERE id=?',
                               (_json({'status': 'blocked', 'reason': 'Interrupted model dispatch has unknown outcome; '
                                       'preserve raw artifacts for explicit recovery, do not reroll'}),
                                time.time(), row['id']))
                    continue
                token = uuid4().hex
                db.execute("UPDATE issues SET status='running',owner_pid=?,owner_start=?,owner_token=?,updated=? "
                           'WHERE id=?', (os.getpid(), _process_start(os.getpid()), token, time.time(), row['id']))
                claimed = self._row(db.execute('SELECT * FROM issues WHERE id=?', (row['id'],)).fetchone())
                return claimed
        return None

    @staticmethod
    def _owned(db, issue_id, token):
        row = db.execute('SELECT owner_token FROM issues WHERE id=?', (issue_id,)).fetchone()
        if row is None or row[0] != token:
            raise ValueError('Maintenance worker no longer owns this issue')

    def update(self, issue_id, token, *, status=None, context=None, checks=None, outcome=None, release_owner=False):
        if status is not None and status not in STATUSES:
            raise ValueError('Unknown maintenance issue status')
        fields, values = ['updated=?'], [time.time()]
        for name, value in [('status', status), ('context_json', _json(context) if context is not None else None),
                            ('checks_json', _json(checks) if checks is not None else None),
                            ('outcome_json', _json(outcome) if outcome is not None else None)]:
            if value is not None:
                fields.append(name + '=?')
                values.append(value)
        if type(release_owner) is not bool:
            raise ValueError('release_owner must be boolean')
        if release_owner or status in ('published', 'rejected', 'blocked'):
            fields.extend(['owner_pid=NULL', 'owner_start=NULL', 'owner_token=NULL'])
        with self._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            self._owned(db, issue_id, token)
            db.execute('UPDATE issues SET ' + ','.join(fields) + ' WHERE id=?', (*values, issue_id))

    def model_step(self, issue_id, token, stage, model, payload):
        from .execution import ExecutionStopped, RequestExecution, get_current_execution
        execution = get_current_execution()
        if execution is None and isinstance(getattr(model, 'execution', None), RequestExecution):
            execution = model.execution
        if execution is not None:
            execution.checkpoint()
        from packages.plugins.memory.src.tei_memory.model_config import public_config
        identity = public_config(model._config) if hasattr(model, '_config') else {
            'fixture_backend': type(model).__module__ + '.' + type(model).__qualname__,
            'purpose': getattr(model, 'purpose', None)}
        prompt = PLAN_PROMPT if stage == 'plan' else REVIEW_PROMPT
        schema = plan_schema() if stage == 'plan' else {
            'type': 'object', 'additionalProperties': False,
            'properties': {'approved': {'type': 'boolean'}, 'reason': {'type': 'string'}},
            'required': ['approved', 'reason']}
        request = {'payload': payload, 'prompt': prompt, 'schema': schema, 'model_identity': identity}
        digest = _digest(request)
        with self._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            self._owned(db, issue_id, token)
            old = db.execute('SELECT * FROM steps WHERE issue_id=? AND stage=?', (issue_id, stage)).fetchone()
            if old is not None:
                import json
                if _digest(json.loads(old['request_json'])) != old['request_digest']:
                    raise SourcePackBlocked('Saved maintenance request digest mismatch')
                if old['request_digest'] != digest:
                    raise SourcePackBlocked('Previously completed maintenance request differs; explicit new evidence required')
                if old['status'] != 'completed':
                    raise SourcePackBlocked('Previous model attempt is incomplete or failed; no automatic semantic reroll')
                return json.loads(old['output_json'])
            if execution is not None:
                execution.checkpoint()
            db.execute('INSERT INTO steps VALUES(?,?,?,?,?,?,?)',
                       (issue_id, stage, digest, _json(request), 'started', None, None))
        before = len(execution.to_dict()['ledger']) if execution is not None else None
        try:
            if execution is not None:
                execution.checkpoint()
            output = model.request(deepcopy(payload))
            encoded = _json(output)
        except BaseException as error:
            new_calls = execution.to_dict()['ledger'][before:] if execution is not None else None
            known_unstarted = (isinstance(error, ExecutionStopped) and new_calls is not None
                and all(row.get('attempts') == 0 and row.get('output_characters', 0) == 0 for row in new_calls))
            with self._connect() as db:
                db.execute('BEGIN IMMEDIATE')
                self._owned(db, issue_id, token)
                if known_unstarted:
                    # Only ledger-proven zero dispatch may lose its provisional
                    # started marker. Any unknown/real attempt remains failed,
                    # preserving the prohibition on semantic rerolls.
                    db.execute("DELETE FROM steps WHERE issue_id=? AND stage=? AND request_digest=? AND status='started'",
                               (issue_id, stage, digest))
                else:
                    db.execute("UPDATE steps SET status='failed',error_type=? WHERE issue_id=? AND stage=?",
                               (type(error).__name__, issue_id, stage))
            raise
        with self._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            self._owned(db, issue_id, token)
            db.execute("UPDATE steps SET status='completed',output_json=? WHERE issue_id=? AND stage=?",
                       (encoded, issue_id, stage))
        return deepcopy(output)


class MaintenanceWorker:
    def __init__(self, queue, repository, planner, reviewer, *, constraints=None,
                 source_resolver=None, max_chars=160_000):
        # Reuse the same purpose guards as the explicit synchronous API.
        MaintenanceService(repository, planner, reviewer)
        self.queue, self.repository = queue, repository
        self.planner, self.reviewer, self.constraints = planner, reviewer, constraints
        self.source_resolver, self.max_chars = source_resolver, max_chars

    def run_once(self, base_store, base_version):
        issue = self.queue.claim(repository_id=str(self.repository.path.resolve()), base_version=base_version)
        if issue is None:
            return {'status': 'idle'}
        identifier, token = issue['id'], issue['owner_token']
        checks = deepcopy(issue['checks'])
        phase = 'source'
        def save(**kwargs):
            self.queue.update(identifier, token, checks=checks, **kwargs)
        try:
            from .execution import ExecutionStopped, get_current_execution
            execution = get_current_execution()
            if execution is not None:
                execution.checkpoint()
            snapshot = self.repository.snapshot(base_store, base_version=base_version)
            if issue['evidence'].get('repository_id') != snapshot.repository_id:
                raise SourcePackBlocked('Issue belongs to a different navigation repository')
            if ((issue['base_version'], issue['navigation_version']) != (snapshot.base_version, snapshot.version)
                    or issue['evidence']['navigation_content_digest'] != snapshot.content_digest):
                steps = self.queue.completed_steps(identifier)
                prior_context = issue['context'] or {}
                prior_pack = prior_context.get('source_pack')
                semantic = checks.get('semantic', {})
                complete_source_review = (isinstance(prior_pack, dict)
                    and prior_context.get('source_pack_digest') == _digest(prior_pack)
                    and semantic.get('source_pack_digest') == prior_context['source_pack_digest']
                    and semantic.get('plan_digest') == _digest(steps.get('plan'))
                    and semantic.get('review_digest') == _digest(steps.get('review'))
                    and all(checks.get(kind, {}).get('passed') is True
                            for kind in ('source', 'structural', 'reference', 'semantic')))
                if (base_version == issue['base_version'] and set(steps) == {'plan', 'review'}
                        and steps['review'].get('approved') is True
                        and complete_source_review
                        and self.repository.matches_publication(base_version=base_version,
                            previous_version=issue['navigation_version'], plan=steps['plan'], review=steps['review'],
                            source_proof=prior_context['source_pack_digest'])):
                    outcome = {'status': 'published', 'issue_id': identifier,
                               'previous_version': issue['navigation_version'],
                               'next_version': issue['navigation_version'] + 1,
                               'plan': steps['plan'], 'review': steps['review'], 'recovered_publication': True}
                    save(status='published', outcome=outcome)
                    return outcome
                raise SourcePackBlocked('Issue navigation/base version is stale; no automatic replan')
            context = maintenance_source_context(snapshot, issue['observations'],
                source_resolver=self.source_resolver, max_chars=self.max_chars,
                allowed_scopes=issue['evidence'].get('allowed_scopes'))
            if issue['context'] is not None and issue['context'] != context:
                raise SourcePackBlocked('Pinned maintenance source context changed')
            checks['source'] = {'passed': True, 'digest': context['source_pack_digest']}
            save(context=context)
            phase = 'planning'
            plan = self.queue.model_step(identifier, token, 'plan', self.planner,
                                        {'task': 'plan_navigation_changes', **context})
            try:
                apply_plan(snapshot, plan)
                checks['structural'] = {'passed': True, 'plan_digest': _digest(plan)}
            except (ValueError, TypeError, KeyError) as error:
                checks['structural'] = {'passed': False, 'error': str(error)}
                raise SourcePackBlocked('Plan failed structural validation') from error
            try:
                _check_visible_plan(plan, context)
                checks['reference'] = {'passed': True}
            except (ValueError, TypeError, KeyError) as error:
                checks['reference'] = {'passed': False, 'error': str(error)}
                raise SourcePackBlocked('Plan failed reviewed-reference validation') from error
            if not plan['operations']:
                outcome = {'status': 'no_changes', 'issue_id': identifier, 'previous_version': snapshot.version,
                           'next_version': snapshot.version, 'plan': plan}
                save(status='rejected', outcome=outcome)
                return outcome
            review_payload = {'task': 'review_navigation_changes', **context, 'plan': plan}
            check_maintenance_budget(review_payload, self.max_chars)
            save(status='needs_review')
            phase = 'semantic'
            review = self.queue.model_step(identifier, token, 'review', self.reviewer, review_payload)
            if (not isinstance(review, dict) or set(review) != {'approved', 'reason'}
                    or type(review['approved']) is not bool):
                raise SourcePackBlocked('Review must contain exactly approval boolean and reason')
            _text(review['reason'], 'Review reason')
            checks['semantic'] = {'passed': review['approved'], 'review_digest': _digest(review),
                                  'source_pack_digest': context['source_pack_digest'], 'plan_digest': _digest(plan)}
            if not review['approved']:
                outcome = {'status': 'rejected', 'issue_id': identifier, 'previous_version': snapshot.version,
                           'next_version': snapshot.version, 'plan': plan, 'review': review}
                save(status='rejected', outcome=outcome)
                return outcome
            # Persist the completed exact review before CAS. If publication won
            # but the worker died before its queue update, recovery can prove it
            # from repository version+plan+review rather than dispatching again.
            save()
            phase = 'publication'
            version = self.repository.publish(snapshot, plan, review,
                identity_constraints=self.constraints, source_proof=context['source_pack_digest'],
                source_pack=context['source_pack'], source_resolver=self.source_resolver)
            outcome = {'status': 'published', 'issue_id': identifier, 'previous_version': snapshot.version,
                       'next_version': version, 'plan': plan, 'review': review}
            save(status='published', outcome=outcome)
            return outcome
        except BaseException as error:
            if (phase == 'publication' and self.repository.matches_publication(
                    base_version=issue['base_version'], previous_version=issue['navigation_version'],
                    plan=plan, review=review, source_proof=context['source_pack_digest'])):
                outcome = {'status': 'published', 'issue_id': identifier,
                           'previous_version': issue['navigation_version'],
                           'next_version': issue['navigation_version'] + 1,
                           'plan': plan, 'review': review, 'recovered_publication': True}
                current = self.queue.get(identifier)
                if current['status'] != 'published':
                    # Storage errors may surface after L1 committed. Never
                    # relabel an established commit as a rejected/blocked plan.
                    save(status='published', outcome=outcome)
                if not isinstance(error, Exception):
                    raise
                return outcome
            from .execution import ExecutionStopped
            if isinstance(error, ExecutionStopped):
                with self.queue._connect() as db:
                    incomplete = db.execute("SELECT 1 FROM steps WHERE issue_id=? AND status!='completed' LIMIT 1",
                                            (identifier,)).fetchone()
                if incomplete is None:
                    completed = self.queue.completed_steps(identifier)
                    status = 'needs_review' if 'plan' in completed else 'pending'
                    outcome = {'status': status, 'issue_id': identifier, 'stop_reason': error.reason,
                               'reason': 'Stopped before new dispatch or commit; completed exact replies retained'}
                    save(status=status, outcome=outcome, release_owner=True)
                    return outcome
            checks.setdefault(phase, {'passed': False, 'error_type': type(error).__name__})
            outcome = {'status': 'blocked', 'issue_id': identifier,
                       'reason': str(error) if isinstance(error, (SourcePackBlocked, ValueError))
                                 else f'Maintenance dispatch failed: {type(error).__name__}'}
            save(status='blocked', outcome=outcome)
            if not isinstance(error, Exception):
                raise
            return outcome
