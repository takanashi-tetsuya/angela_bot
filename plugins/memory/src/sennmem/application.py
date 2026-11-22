"""Public, read-only application boundary around the unchanged memory engine."""
from __future__ import annotations

from dataclasses import asdict
from contextlib import contextmanager
from copy import copy, deepcopy
import hashlib
import json
import math
from numbers import Real
from pathlib import Path
import sqlite3
import threading

from .exploration import MemoryEngine
from .store import MemoryStore


from .contracts import MODES, MODE_ENTRY_OPTIONS, RecallRequest, RecallResult
from .execution import RequestExecution, ExecutionModel, ExecutionStopped
from .graph_cache import get_graph, CachedStore
_background_slots = threading.BoundedSemaphore(2)


def _activation_rank(row):
    """Keep DAG ordering even when a positive long-path score underflows."""
    if 'log_activation' in row:
        return row['log_activation']
    return math.log(row['activation']) if row['activation'] > 0 else -math.inf


class _ReadOnlyStore(MemoryStore):
    def __init__(self, path):
        self.path = path
        self._connection = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute('PRAGMA query_only=ON')
        self._savepoint = 0


class MemoryApplication:
    """One pinned database version; validation happens once, never per question.

    Published releases are immutable. A changed raw database is rejected rather
    than silently mixing versions. Callers create a new application to reload.
    """

    def __init__(self, database, policy=None, *, navigation_repository=None, maintenance=None,
                 adjudicator=None, maintenance_queue=None, execution_artifacts=None, maintenance_worker=None,
                 association_repository=None, answer_capture=None, growth_workers=None, domain='local'):
        self.policy = policy
        self.adjudicator, self.maintenance_queue = adjudicator, maintenance_queue
        self.execution_artifacts = Path(execution_artifacts) if execution_artifacts is not None else None
        self.maintenance_worker = maintenance_worker
        self.association_repository = association_repository
        self.answer_capture = answer_capture
        self.growth_workers = dict(growth_workers or {})
        self.domain = domain
        self._maintenance = maintenance
        self._navigation_repository = navigation_repository or getattr(maintenance, 'repository', None)
        if (maintenance is not None and navigation_repository is not None
                and maintenance.repository is not navigation_repository):
            raise ValueError('Maintenance and retrieval must share the same navigation repository')
        location = Path(database).resolve()
        self._catalog = None
        self.manifest = None
        if location.is_dir():
            self.manifest = json.loads((location / 'manifest.json').read_text())
            for name in ('memory.sqlite', 'catalog.sqlite'):
                with (location / name).open('rb') as stream:
                    if hashlib.file_digest(stream, 'sha256').hexdigest() != self.manifest['files'][name]:
                        raise ValueError('Published release hash mismatch')
            self._catalog = sqlite3.connect((location / 'catalog.sqlite').as_uri() + '?mode=ro',
                                            uri=True, check_same_thread=False)
            self._catalog.row_factory = sqlite3.Row
            location = location / 'memory.sqlite'
        self.path = location
        self._lock = threading.RLock()
        self._lifecycle = threading.Condition(self._lock)
        self._active_requests = {}
        self._closing = False
        self._store = _ReadOnlyStore(self.path)
        try:
            if self._store._db.execute('PRAGMA integrity_check').fetchall()[0][0] != 'ok':
                raise ValueError('Invalid SQLite integrity')
            if self._store._db.execute('PRAGMA foreign_key_check').fetchall():
                raise ValueError('Invalid memory foreign keys')
            with MemoryStore(':memory:') as validator:
                validator.import_document(self._store.export_document())
            with self.path.open('rb') as stream:
                self.snapshot_version = hashlib.file_digest(stream, 'sha256').hexdigest()
            self.release_binding = {'memory_sha256': self.snapshot_version}
            if self.manifest is not None:
                self.release_binding['catalog_sha256'] = self.manifest['files']['catalog.sqlite']
                with (self.path.parent / 'manifest.json').open('rb') as stream:
                    self.release_binding['manifest_sha256'] = hashlib.file_digest(stream, 'sha256').hexdigest()
            self._signature = self._file_signature()
            self._graph = get_graph(self._store, self.snapshot_version)
        except BaseException:
            self._store.close()
            if self._catalog is not None:
                self._catalog.close()
            raise

    def capabilities(self=None):
        result = {'modes': list(MODES), 'read_only': True, 'resume': False, 'learning': False,
                'requirement_adjudication': False, 'visible_context_used_as_evidence': False}
        policy = self.policy if self is not None else None
        result.update(policy.capabilities() if hasattr(policy, 'capabilities') else {
            'execution_policy': getattr(policy, 'name', 'fixed_relation_baseline'),
            'entry_ranking': 'pq16', 'automatic_index_write': False})
        if self is not None and self._maintenance is not None:
            result.update(reviewed_index_updates=True, index_update_visibility='next_retrieval',
                          automatic_index_write=False, index_review_purpose='main_review')
        result.update(l2_read_only=not bool(self is not None and self.association_repository is not None), query_records_issues=bool(self is not None
                          and self.maintenance_queue is not None and self._navigation_repository is not None),
                      l1_maintenance_enabled=bool(self is not None and (
                          self.maintenance_worker is not None or 'l1' in self.growth_workers)),
                      requirement_adjudication=bool(self is not None and self.adjudicator is not None),
                      query_waits_for_maintenance=False, request_cancellation=True,
                      complete_means='all_answer_requirements_supported_by_model')
        result.update(answer_growth_enabled=bool(self is not None and self.answer_capture is not None),
                      association_updates=bool(self is not None and self.association_repository is not None),
                      maintenance_lanes_independent=True, published_base_read_only=True)
        if self is not None and 'l1' in self.growth_workers:
            result.update(reviewed_index_updates=True, index_update_visibility='next_retrieval',
                          automatic_index_write=False, index_review_purpose='main_review')
        return result

    def _file_signature(self):
        paths = [self.path]
        if self.manifest is not None:
            paths.extend([self.path.parent / 'catalog.sqlite', self.path.parent / 'manifest.json'])
        result = []
        for path in paths:
            stat = path.stat()
            wal = Path(str(path) + '-wal')
            result.append((stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns,
                           (wal.stat().st_size, wal.stat().st_mtime_ns) if wal.exists() else None))
        return tuple(result)

    @contextmanager
    def _lease(self, execution, *, include_association_overlay=True):
        if type(include_association_overlay) is not bool:
            raise ValueError('include_association_overlay must be a boolean')
        with self._lifecycle:
            if self._closing:
                raise ValueError('Application is closing')
            if self._file_signature() != self._signature:
                raise ValueError('Snapshot changed; reload the application')
            if execution.request_id in self._active_requests:
                raise ValueError('Request ID is already active')
            self._active_requests[execution.request_id] = execution
        store, catalog = None, None
        try:
            store = _ReadOnlyStore(self.path)
            if self.manifest is not None:
                catalog = sqlite3.connect((self.path.parent / 'catalog.sqlite').as_uri() + '?mode=ro', uri=True)
                catalog.row_factory = sqlite3.Row
            def source_guard():
                if self._file_signature() != self._signature:
                    raise ValueError('Snapshot changed; reload the application')
            version = (self.snapshot_version, self.manifest['files']['catalog.sqlite'] if self.manifest else None)
            anchor = CachedStore(store, self._graph, version=version, source_guard=source_guard)
            anchor.release_binding = dict(self.release_binding)
            view = anchor
            # Bootstrap QA reads the pinned immutable source. It can share the
            # base graph without constructing one full edge overlay per task.
            if include_association_overlay and self.association_repository is not None:
                overlay = self.association_repository.snapshot(anchor, base_version=self.snapshot_version)
                version = (*version, overlay.repository_id, overlay.revision, overlay.content_digest)
                view = CachedStore(overlay, get_graph(overlay, version), version=version, source_guard=source_guard)
                view.association_revision = overlay.revision
            else:
                view.association_revision = 0
            view.provenance_anchor = anchor
            view.immutable_base = anchor
            yield view, catalog
        finally:
            # A failed ledger write or connection close must not retain a
            # request forever and make application.close() wait on a ghost.
            import sys
            primary_error = sys.exc_info()[1]
            cleanup_error = None
            for close in (execution.close, store.close if store is not None else None,
                          catalog.close if catalog is not None else None):
                if close is not None:
                    try:
                        close()
                    except BaseException as error:
                        cleanup_error = cleanup_error or error
            with self._lifecycle:
                self._active_requests.pop(execution.request_id, None)
                self._lifecycle.notify_all()
            if cleanup_error is not None and primary_error is None:
                raise cleanup_error

    def cancel(self, request_id):
        with self._lifecycle:
            execution = self._active_requests.get(request_id)
            if execution is not None:
                execution.cancel()
            return execution is not None

    def run_maintenance_once(self, *, time_limit=600):
        """A separate background budget; never invoked synchronously by recall."""
        if isinstance(time_limit, bool) or not isinstance(time_limit, Real) or not math.isfinite(time_limit) or time_limit <= 0:
            raise ValueError('Background time_limit must be positive and finite')
        if self.maintenance_worker is None:
            return {'status': 'disabled'}
        if not _background_slots.acquire(blocking=False):
            return {'status': 'background_capacity'}
        from .contracts import BudgetLimits
        from .maintenance_queue import MaintenanceWorker
        request = RecallRequest('Investigate a queued navigation issue', budget=BudgetLimits(
            time_seconds=min(600, time_limit), model_calls=6, input_characters=2_000_000,
            output_characters=250_000, per_request_concurrency=1))
        ledger_path = (self.execution_artifacts / ('maintenance-' + request.request_id + '.json')
                       if self.execution_artifacts is not None else None)
        execution = RequestExecution(request, ledger_path=ledger_path)
        worker = self.maintenance_worker
        try:
            if (self._navigation_repository is not None
                    and Path(worker.repository.path).resolve() != Path(self._navigation_repository.path).resolve()):
                raise ValueError('Background maintenance and retrieval must share the navigation repository')
            if (self.maintenance_queue is not None
                    and Path(worker.queue.path).resolve() != Path(self.maintenance_queue.path).resolve()):
                raise ValueError('Background maintenance and retrieval must share the issue queue')
            def budgeted(backend):
                wrapped = ExecutionModel(backend, execution)
                # Persistent step receipts bind the configured provider/model,
                # even though wire accounting is request-local. The queue uses
                # public_config, so credentials never enter its step identity.
                if hasattr(backend, '_config'):
                    wrapped._config = backend._config
                return wrapped
            scoped_worker = MaintenanceWorker(worker.queue, worker.repository,
                budgeted(worker.planner), budgeted(worker.reviewer),
                constraints=worker.constraints, source_resolver=worker.source_resolver, max_chars=worker.max_chars)
            with self._lease(execution) as (store, _), execution.activate():
                # An empty current-version claim is not proof that a sidecar
                # belongs to this source. Check its binding without rebuilding
                # or reloading the full L1 merely to discover an idle queue.
                with sqlite3.connect(Path(worker.repository.path).resolve().as_uri() + '?mode=ro', uri=True) as db:
                    row = db.execute('SELECT base_version FROM versions ORDER BY version DESC LIMIT 1').fetchone()
                if row is not None and row[0] != self.snapshot_version:
                    raise ValueError('Navigation sidecar belongs to a different second-layer release')
                execution.checkpoint()
                return scoped_worker.run_once(store, self.snapshot_version)
        finally:
            _background_slots.release()

    def record_answer(self, capture_id, answer, *, user_id=None):
        """Record final guarded text only; enqueue independent jobs without inference."""
        if self.answer_capture is None:
            return {'status': 'disabled'}
        with self._lifecycle:
            if self._file_signature() != self._signature:
                raise ValueError('Immutable source changed')
            return self.answer_capture.finalize(capture_id, answer, domain=self.domain, user_id=user_id)

    def run_growth_once(self, lane, *, time_limit=600, review_concurrency=None):
        """Run exactly one independently owned lane; neither lane invokes the other."""
        if lane not in {'l1', 'association'}:
            raise ValueError('Unknown answer maintenance lane')
        if (isinstance(time_limit, bool) or not isinstance(time_limit, Real)
                or not math.isfinite(time_limit) or not 0 < time_limit <= 600):
            raise ValueError('Background time_limit must be finite and in (0,600]')
        worker = self.growth_workers.get(lane)
        review_concurrency = (getattr(worker, 'review_concurrency', 1)
                              if review_concurrency is None else review_concurrency)
        if type(review_concurrency) is not int or not 1 <= review_concurrency <= 32:
            raise ValueError('Background review_concurrency must be an integer in 1..32')
        if worker is None:
            return {'status': 'disabled', 'lane': lane}
        if not _background_slots.acquire(blocking=False):
            return {'status': 'background_capacity', 'lane': lane}
        from .contracts import BudgetLimits
        request = RecallRequest('Review one queued answer maintenance event', budget=BudgetLimits(
            time_seconds=time_limit, model_calls=32, per_request_concurrency=review_concurrency))
        execution = RequestExecution(request, ledger_path=(
            self.execution_artifacts / ('growth-' + lane + '-' + request.request_id + '.json')
            if self.execution_artifacts is not None else None))
        try:
            repository = self._navigation_repository if lane == 'l1' else self.association_repository
            if repository is None or Path(worker.repository.path).resolve() != Path(repository.path).resolve():
                raise ValueError('Answer worker and retrieval must share their lane repository')
            if self.answer_capture is not None:
                coordinator = self.answer_capture.coordinator
                queue = coordinator.l1_queue if lane == 'l1' else coordinator.association_queue
                if Path(worker.queue.path).resolve() != Path(queue.path).resolve():
                    raise ValueError('Answer worker must use its independent lane queue')
            with self._lease(execution) as (store, catalog), execution.activate():
                # Scope filtering is performed against immutable provenance by
                # each worker's view factory, never against editable L1 labels.
                scoped = copy(worker)
                scoped.review_concurrency = review_concurrency
                scoped.planner = ExecutionModel(worker.planner, execution)
                scoped.reviewer = ExecutionModel(worker.reviewer, execution)
                def authorized_view(event):
                    execution.training_provenance = {'domain': event.domain,
                        'base_version': event.base_version, 'scopes': event.scopes,
                        'navigation_revision': event.navigation_revision,
                        'association_revision': event.association_revision, 'event_id': event.id}
                    current = store
                    if self.association_repository is not None:
                        overlay = self.association_repository.snapshot(store.immutable_base,
                                                                      base_version=self.snapshot_version)
                        version = (*store.immutable_base.graph_version, overlay.repository_id,
                                   overlay.revision, overlay.content_digest)
                        current = CachedStore(overlay, get_graph(overlay, version), version=version,
                                              source_guard=store.source_guard)
                    if event.scopes is None:
                        return current
                    from .scope import ScopedStore
                    return ScopedStore(current, event.scopes, catalog=catalog,
                                       provenance_base=store.provenance_anchor)
                scoped.source_view = authorized_view
                return scoped.run_once(store.immutable_base, base_version=self.snapshot_version, domain=self.domain) or {
                    'status': 'idle', 'lane': lane}
        finally:
            _background_slots.release()

    def recall(self, request: RecallRequest, *, exploration_options=None):
        ledger_path = (self.execution_artifacts / (hashlib.sha256(request.request_id.encode()).hexdigest() + '.json')
                       if self.execution_artifacts is not None else None)
        execution = RequestExecution(request, ledger_path=ledger_path)
        with self._lease(execution) as (base, catalog), execution.activate():
            store = (self._navigation_repository.snapshot(base, base_version=self.snapshot_version)
                     if self._navigation_repository is not None else base)
            if request.allowed_scopes is not None:
                from .scope import ScopedStore
                store = ScopedStore(store, request.allowed_scopes, catalog=catalog, provenance_base=base.provenance_anchor)
            from .aliases import AliasView
            unrestricted_release = self.manifest is not None and request.allowed_scopes is None
            # Only the verified immutable source can contribute definitions to
            # the persistent PQ cache, including on a sidecar's initial revision.
            overlay = self._navigation_repository is not None
            published_base = None
            if unrestricted_release and overlay:
                published_base = AliasView(base.immutable_base, catalog, source_version=self.snapshot_version,
                                           cache_published_nodes=True)
            store = AliasView(store, catalog, source_version=base.graph_version,
                              allowed_scopes=request.allowed_scopes,
                              cache_published_nodes=unrestricted_release and not overlay,
                              published_pq16_base=published_base)
            navigation_version = str(getattr(store, 'version', self.snapshot_version))
            association_revision = base.association_revision
            execution.training_provenance = {
                'domain': self.domain, 'base_version': self.snapshot_version,
                'scopes': request.allowed_scopes, 'navigation_revision': navigation_version,
                'association_revision': association_revision, 'request_id': request.request_id}
            context = {**request.conversation_context(), 'snapshot_version': self.snapshot_version,
                       'navigation_version': navigation_version, 'request_id': request.request_id,
                       'association_revision': association_revision,
                       'session_id': request.session_id, 'user_id': request.user_id,
                       'allowed_scopes': request.allowed_scopes,
                       'context_is_evidence': False}
            options = dict(MODES[request.mode])
            options.update(MODE_ENTRY_OPTIONS[request.mode])
            allowed = set(options) | {'intent', 'seeds', 'scope', 'candidate_threshold',
                       'diffusion_damping', 'diffusion_mode', 'diffusion_hops', 'diffusion_budget',
                       'seed_budget', 'min_seed_expansions'}
            if exploration_options is not None:
                if not isinstance(exploration_options, dict) or set(exploration_options) - allowed:
                    raise ValueError('Unknown exploration options')
                options.update(exploration_options)
            from .exploration import validate_diffusion_options
            validate_diffusion_options(options.get('diffusion_mode', 'dag'),
                                       options.get('diffusion_hops'), options.get('diffusion_budget'))
            display_limit = min(request.display_limit, options['top_k'])
            options['top_k'] = request.budget.candidate_limit
            policy = self.policy.fork() if hasattr(self.policy, 'fork') else copy(self.policy)
            if policy is self.policy and hasattr(policy, 'model'):
                policy = copy(policy)
            if hasattr(policy, 'model'):
                policy.model = ExecutionModel(policy.model, execution)
                # Rebuild the branch adapter after replacing the seed backend.
                from .controller import _BranchModel
                if hasattr(policy, 'command'):
                    policy.command = copy(policy.command)
                    policy.command.model = _BranchModel(policy.model)
            candidates, traces, requirements, adjudication = {}, [], [], None
            stop_reason = None
            for round_number in range(1, max(1, request.budget.adjudication_rounds) + 1):
                try:
                    execution.checkpoint()
                    current_context = deepcopy(context)
                    if round_number > 1:
                        current_context['evidence_gaps'] = adjudication.to_dict()
                        current_context['prior_search'] = traces[-1].get('seed_selection', {})
                        current_context['exclude_entry_ids'] = list(traces[-1].get('seeds', {}))
                        current_context['supplemental_search'] = True
                        current_context['frozen_requirements'] = deepcopy(requirements)
                    if hasattr(policy, 'retrieve'):
                        trace = policy.retrieve(store, request.question, context=current_context,
                                                execution=execution, **options)
                    else:
                        trace = MemoryEngine(store, policy).retrieve(request.question,
                                                context=current_context, execution=execution, **options)
                    traces.append(trace)
                    if len(traces) == 1:
                        requirements = trace.get('seed_selection', {}).get('requirements', requirements)
                    for row in trace['episodes']:
                        old = candidates.get(row['id'])
                        if old is None or _activation_rank(old) < _activation_rank(row):
                            candidates[row['id']] = row
                    ranked = sorted(candidates.values(), key=lambda row: (-_activation_rank(row), row['id']))
                    evidence = self._evidence(ranked[:request.budget.candidate_limit], store, catalog)
                    if execution.stop_reason:
                        stop_reason = execution.stop_reason
                        break
                    if trace.get('diffusion', {}).get('status') == 'interrupted':
                        stop_reason = trace.get('stop_reason') or trace['diffusion'].get('stop_reason')
                        break
                    if self.adjudicator is None or request.budget.adjudication_rounds == 0:
                        stop_reason = 'adjudication_disabled'
                        break
                    from .evidence import normalize_requirements
                    required = normalize_requirements(requirements, request.question)
                    adjudication = self.adjudicator.adjudicate(request, evidence, required,
                        snapshot_version=self.snapshot_version, navigation_version=navigation_version,
                        association_revision=association_revision,
                        round_number=round_number, execution=execution)
                    if adjudication.complete:
                        stop_reason = 'answer_supported'
                        break
                    if adjudication.status == 'invalid_response':
                        stop_reason = 'invalid_adjudication'
                        break
                    if round_number >= request.budget.adjudication_rounds:
                        stop_reason = 'adjudication_round_limit'
                        break
                except ExecutionStopped as error:
                    stop_reason = error.reason
                    break
            if self._file_signature() != self._signature:
                raise ValueError('Snapshot changed during recall')
            ranked = sorted(candidates.values(), key=lambda row: (-_activation_rank(row), row['id']))
            judged = adjudication.to_dict() if adjudication is not None else {}
            results = judged.get('judgments', judged.get('requirement_results', []))
            quoted_ids = {quote['episode_id'] for row in results for quote in row.get('quotes', [])}
            finding_ids = {identifier for finding in (*judged.get('identity_ambiguities', []),
                            *judged.get('issues', [])) for identifier in finding['episode_ids']}
            # The second round can exhaust its budget after adding candidates
            # but before a new judgement. Keep every source of the last complete
            # judgement, even when a newer high-activation entry displaced it
            # from the per-round candidate portfolio.
            final_rows = list(ranked[:request.budget.candidate_limit])
            chosen_ids = {row['id'] for row in final_rows}
            for identifier in sorted((quoted_ids | finding_ids) - chosen_ids):
                if identifier not in candidates:
                    raise ValueError('A retained judgement references an unavailable candidate source')
                final_rows.append(candidates[identifier])
            evidence = self._evidence(final_rows, store, catalog)
            trace = traces[-1] if traces else {'status': 'budget_exhausted', 'episodes': [],
                    'exploration': {'trace': []}, 'seed_selection': {'index_scan_complete': False}}
            trace['search_rounds'] = traces[:-1]
            trace['execution'] = execution.to_dict()
            issue_ids = []
            queue = self.maintenance_queue
            if queue is not None and self._navigation_repository is not None:
                observations = [row for item in traces for row in item.get('exploration', {}).get('trace', [])]
                if adjudication is not None:
                    findings = adjudication.to_dict()
                    by_episode = {row['episode_id']: row for row in evidence}
                    for finding in (*findings.get('identity_ambiguities', []), *findings.get('issues', [])):
                        episode_ids = set(finding['episode_ids'])
                        concept_ids = {association['concept_id'] for key in episode_ids
                                       for association in by_episode[key]['associations']}
                        owners = {link.abstract_id for link in store.hardlinks()
                                  if ((link.target_kind == 'episode' and link.target_id in episode_ids)
                                      or (link.target_kind == 'concept' and link.target_id in concept_ids))}
                        for identifier in sorted(owners):
                            observations.append({'node_id': identifier, 'questionable_edges': [],
                                'node_proposals': [{'node_id': identifier, 'reason': finding['reason']}],
                                'source_finding': finding})
                try:
                    issue_ids = queue.submit(store, observations,
                                {'request_id': request.request_id, 'user_id': request.user_id,
                                 'session_id': request.session_id, 'allowed_scopes': request.allowed_scopes})
                except Exception as error:
                    trace['maintenance_queue'] = {'status': 'enqueue_failed', 'error_type': type(error).__name__}
            support = adjudication.answer_support if adjudication is not None else 'unknown'
            missing = tuple(row.get('reason', row.get('requirement_id', 'Missing evidence'))
                            for row in results if row['status'] != 'supported')
            if not results:
                missing = ('Requirement-level support has not been adjudicated.',)
            supported_ids = quoted_ids
            evidence.sort(key=lambda row: (row['episode_id'] not in supported_ids, -_activation_rank(row), row['episode_id']))
            # Supplemental retrieval starts another frontier; finishing it does
            # not finish a previous round's unvisited branches or entry ranges.
            unfinished_rounds = [index for index, item in enumerate(traces, 1)
                if item['status'] != 'complete'
                or not item.get('seed_selection', {}).get('index_scan_complete', True)]
            frontier_complete = bool(traces) and all(item['status'] == 'complete' for item in traces)
            search_complete = bool(traces) and not unfinished_rounds
            exploration_status = ('budget_exhausted' if any(item['status'] == 'budget_exhausted'
                                  for item in traces) else trace['status'])
            search_round_details = []
            for index, item in enumerate(traces, 1):
                selection = item.get('seed_selection', {})
                selection_stop_reasons = selection.get('stop_reasons')
                if selection_stop_reasons is None:
                    selection_stop_reasons = ([selection['stop_reason']]
                        if selection.get('stop_reason') else [])
                search_round_details.append({
                    'round': index, 'exploration_status': item['status'],
                    'exploration_stop_reason': item.get('stop_reason'),
                    'pending_frontier': item.get('exploration', {}).get('pending'),
                    'no_seeds': item['status'] == 'no_seeds',
                    'selection_status': selection.get('status'),
                    'selection_stop_reason': selection.get('stop_reason'),
                    'selection_stop_reasons': list(selection_stop_reasons),
                    'catalog_scan_complete': selection.get('catalog_scan_complete'),
                    'index_scan_complete': selection.get('index_scan_complete'),
                    'budget_exhausted': item['status'] == 'budget_exhausted'
                        or selection.get('budget_exhausted', False) is True})
            # Incomplete coverage is not a resource limit. Retain actual limits
            # from earlier rounds even when a supplemental frontier finishes.
            exhausted_rounds = [row['round'] for row in search_round_details if row['budget_exhausted']]
            budget_exhausted = bool(execution.stop_reason or exhausted_rounds)
            capture_id = None
            if self.answer_capture is not None and stop_reason != 'cancelled':
                try:
                    observations = [{key: row[key] for key in ('node_id', 'questionable_edges', 'node_proposals')
                                     if key in row} for item in traces
                                    for row in item.get('exploration', {}).get('trace', [])
                                    if row.get('questionable_edges') or row.get('node_proposals')]
                    growth_gaps = list(missing)
                    if observations:
                        growth_gaps.append({'kind': 'navigation_observations', 'items': observations,
                                            'is_source_evidence': False})
                    capture_id = self.answer_capture.capture(request, store, evidence,
                        base_version=self.snapshot_version, navigation_revision=navigation_version,
                        association_revision=association_revision, domain=self.domain, gaps=growth_gaps,
                        source_resolver=lambda table, identifier: self._provenance(table, identifier, catalog=catalog))
                except Exception as error:
                    trace['answer_capture'] = {'status': 'failed', 'error_type': type(error).__name__}
            return RecallResult(status=('budget_exhausted' if budget_exhausted
                                        else 'retrieved' if evidence else 'no_match'),
                complete=bool(adjudication and adjudication.complete), snapshot_version=self.snapshot_version,
                evidence=tuple(evidence[:display_limit]), missing_requirements=missing,
                request_id=request.request_id, navigation_version=navigation_version,
                association_revision=association_revision, maintenance_capture_id=capture_id,
                requirement_results=tuple(results), answer_support=support,
                supporting_evidence=tuple(row for row in evidence if row['episode_id'] in supported_ids),
                exploration_status=exploration_status, stop_reason=stop_reason,
                maintenance_issue_ids=tuple(issue_ids),
                identity_ambiguities=tuple(judged.get('identity_ambiguities', [])),
                metrics={'mode': request.mode, 'candidate_count': min(len(ranked), request.budget.candidate_limit),
                         'retained_source_count': len(evidence), 'evidence_count': min(len(evidence), display_limit),
                         'search_complete': search_complete, 'frontier_complete': frontier_complete,
                         'search_round_count': len(traces), 'unfinished_search_rounds': unfinished_rounds,
                         'search_round_details': search_round_details,
                         'budget_exhausted': budget_exhausted, 'budget_exhausted_rounds': exhausted_rounds,
                         'persistent_memory_modified': False, 'execution': execution.to_dict()}, trace=trace)

    def _evidence(self, rows, store, catalog):
        result = []
        graph = store.diffusion_graph
        for row in rows:
            episode = store.get_episode(row['id'])
            associations = [asdict(value) for value in graph.episode_associations.get(episode.id, ())]
            provenance = self._provenance('episodes', episode.id, catalog=catalog)
            if provenance and isinstance(provenance.get('metadata'), dict):
                metadata = provenance['metadata']
                original_citations = metadata.get('citations', {})
                if isinstance(original_citations, dict):
                    episode_citations = original_citations.get(provenance['original_id'], [])
                elif original_citations == []:
                    # Earlier published catalogs used [] for an empty citation
                    # map. Preserve that absence without inventing locators.
                    episode_citations = []
                else:
                    raise ValueError('Invalid published citation metadata')
                provenance['metadata'] = {'source': metadata.get('source', {}),
                    'citations': {provenance['original_id']: episode_citations}}
            citations = (provenance or {}).get('metadata', {}).get('citations', {})
            result.append({'episode_id': episode.id, 'summary': episode.summary,
                'source': episode.source, 'source_text': episode.source_text, 'activation': row['activation'],
                'associations': associations, 'concepts': [asdict(store.get_concept(value['concept_id'])) for value in associations],
                'support_status': 'unknown', 'provenance': provenance,
                'source_citations': citations, 'entities': self._entities(associations, catalog=catalog),
                'scopes': [provenance['block']] if provenance else list(getattr(store, 'scopes', ()))})
            if 'log_activation' in row:
                result[-1]['log_activation'] = row['log_activation']
        return result

    def _provenance(self, table, identifier, *, catalog=None):
        catalog = catalog if catalog is not None else self._catalog
        if catalog is None:
            return None
        row = catalog.execute(
            'SELECT r.block,r.original_id,b.metadata_json FROM row_ids r JOIN blocks b USING(block) '
            'WHERE r.table_name=? AND r.global_id=?', (table, identifier)).fetchone()
        if row is None:
            raise ValueError('Missing published provenance')
        return {'block': row['block'], 'original_id': row['original_id'],
                'metadata': json.loads(row['metadata_json'])}

    def _entities(self, associations, *, catalog=None):
        catalog = catalog if catalog is not None else self._catalog
        if catalog is None:
            return []
        entities = {}
        for association in associations:
            for row in catalog.execute(
                'SELECT e.id,e.name FROM entities e JOIN entity_members m ON m.entity_id=e.id '
                'WHERE m.concept_id=?', (association['concept_id'],)):
                # SQLite's entity keys are integers. Public evidence and the
                # adjudication schema use stable textual identifiers.
                identifier = str(row['id'])
                entities[identifier] = {'id': identifier, 'name': row['name']}
        return list(entities.values())

    def entity_members(self, name):
        """Exact-name metadata lookup, never new graph edges or seed expansion."""
        with self._lock:
            if self._catalog is None:
                return []
            return [dict(row) for row in self._catalog.execute(
                'SELECT e.id AS entity_id,e.name,m.concept_id FROM names n '
                'JOIN entities e ON e.id=n.entity_id JOIN entity_members m ON m.entity_id=e.id '
                'WHERE n.name=? ORDER BY m.concept_id', (name,))]

    def stats(self):
        with self._lock:
            view = self._store
            if self.association_repository is not None:
                view = self.association_repository.snapshot(view, base_version=self.snapshot_version)
            if self._navigation_repository is not None:
                view = self._navigation_repository.snapshot(view, base_version=self.snapshot_version)
            return view.statistics()

    def close(self):
        with self._lifecycle:
            self._closing = True
            for execution in self._active_requests.values():
                execution.cancel()
            while self._active_requests:
                self._lifecycle.wait(timeout=.1)
            self._store.close()
            if self._catalog is not None:
                self._catalog.close()
                self._catalog = None
