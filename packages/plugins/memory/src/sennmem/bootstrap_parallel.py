"""Bounded Episode pipeline with independent, serial-publication maintenance lanes.

Episode computation may finish out of order. Durable ordinal outcomes retain
coverage and the bootstrap cursor advances only over the settled prefix. Each
lane owns one job at a time, with dependency-safe concurrent item reviews.
"""
from collections import deque
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from contextlib import closing
import sqlite3

from .contracts import RecallRequest, BudgetLimits
from .execution import RequestExecution
from .qa_bootstrap import EpisodeBootstrap


def run_parallel_bootstrap(application, growth, *, max_episodes, episode_order, maintain,
                           on_progress, deadline, stop_requested, retry_deferred, workers, clock):
    from .answer_runtime import _episode_order, _bootstrap_candidate_concepts
    from .answer_capture import source_locator
    order = tuple(_episode_order(application) if episode_order is None else episode_order)
    models = growth['models']
    bootstrap = EpisodeBootstrap(growth['state_root'] / 'bootstrap.sqlite',
        models[growth.get('question_purpose', 'lightweight')], models['main_extraction'],
        growth['coordinator'], episode_order=order)
    setup = RequestExecution(RecallRequest('Prepare parallel Episode initialization'))
    with application._lease(setup, include_association_overlay=False) as (base, _):
        bootstrap.prepare_order(base.immutable_base)
    previous = bootstrap.outcomes()
    if any(row['status'] in {'failed', 'uncertain', 'conflict'} for row in previous):
        raise ValueError('Resolve existing failed or unknown Episode outcomes before parallel continuation')
    pending = deque(bootstrap.pending_ordinals(retry_deferred=retry_deferred)[:max_episodes])
    ready = deque()
    outcomes, maintenance = [], {'l1': [], 'association': []}
    queues = {'l1': growth['coordinator'].l1_queue, 'association': growth['coordinator'].association_queue}
    if maintain:
        growth['coordinator'].reconcile()
    stop_reason, callback_error = None, None
    blocked_lanes = set()
    fatal = {'failed', 'uncertain', 'conflict'}
    backlog_limit = workers * 2
    peak = {'episodes': 0, 'maintenance_lanes': 0, 'queued_maintenance': 0}

    def run_window(ordinal, worker):
        request = RecallRequest('Initialize one Episode window', budget=BudgetLimits(
            time_seconds=600, model_calls=2, per_request_concurrency=1))
        execution = RequestExecution(request)
        with application._lease(execution, include_association_overlay=False) as (base, catalog), execution.activate():
            def locators(store, episode, concepts):
                result = {'release_binding': dict(application.release_binding)}
                for table, kind, rows in (('episodes', 'episode', (episode,)), ('concepts', 'concept', concepts)):
                    for item in rows:
                        provenance = application._provenance(table, item.id, catalog=catalog)
                        citations = (provenance or {}).get('metadata', {}).get('citations', {})
                        original = (provenance or {}).get('original_id')
                        result[kind + ':' + item.id] = source_locator(provenance,
                            {original: citations.get(original, [])} if isinstance(citations, dict) else {},
                            [provenance['block']] if provenance else [])
                return result
            worker.source_locator = locators
            worker.candidate_concepts = lambda store, episode: _bootstrap_candidate_concepts(
                application, store, episode, catalog=catalog)
            # QA only reads immutable L2. Maintenance captures its current lane
            # revision when planning, so no full L1 snapshot per QA task is needed.
            execution.training_provenance = {'domain': application.domain,
                'base_version': application.snapshot_version, 'scopes': None,
                'navigation_revision': 0, 'association_revision': 0}
            return worker.run_once(base.immutable_base, ordinal=ordinal,
                base_version=application.snapshot_version, domain=application.domain,
                navigation_revision=0, association_revision=0, retry_deferred=retry_deferred)

    def emit(row, phase):
        nonlocal callback_error, stop_reason
        if on_progress is None or callback_error is not None:
            return
        try:
            on_progress({'ordinal': row.get('ordinal'), 'episode_id': row.get('episode_id'),
                'status': row['status'], 'event_id': row.get('event_id'), 'phase': phase,
                **({'window': row['window']} if 'window' in row else {}),
                'total_episodes': len(order),
                'parallelism': {'workers': workers, 'active_episodes': len(qa),
                                'active_maintenance_lanes': len(lanes)},
                'maintenance_outcomes': {lane: rows[-1] if rows else None for lane, rows in maintenance.items()}})
        except BaseException as error:
            callback_error, stop_reason = error, 'failure'

    qa, lanes = {}, {}
    with ThreadPoolExecutor(max_workers=workers + 2, thread_name_prefix='growth') as pool:
        while True:
            if stop_reason is None:
                if stop_requested is not None and stop_requested():
                    stop_reason = 'stop_requested'
                elif deadline is not None and clock() >= deadline:
                    stop_reason = 'time_slice'
            counts = {}
            if maintain:
                for lane, queue in queues.items():
                    # Admission only needs state counts, not every historical
                    # completed outcome's JSON (which can grow with the corpus).
                    with closing(sqlite3.connect(queue.path)) as db:
                        counts[lane] = dict(db.execute('SELECT status,COUNT(*) FROM jobs GROUP BY status'))
            queued = max((sum(value.get(s, 0) for s in ('pending', 'running')) for value in counts.values()), default=0)
            peak['queued_maintenance'] = max(peak['queued_maintenance'], queued)
            if stop_reason is None:
                if any(value.get(s, 0) for value in counts.values() for s in fatal):
                    stop_reason = 'failure'
                else:
                    for lane, value in counts.items():
                        if (lane not in lanes and lane not in blocked_lanes
                                and any(value.get(s, 0) for s in ('pending', 'running'))):
                            lanes[lane] = pool.submit(application.run_growth_once, lane,
                                                     review_concurrency=min(workers, 32))
                    while (len(qa) < workers and (ready or pending)
                           and (not maintain or queued + len(qa) < backlog_limit)):
                        ordinal, worker = ready.popleft() if ready else (pending.popleft(), bootstrap.fork())
                        qa[pool.submit(run_window, ordinal, worker)] = (ordinal, worker)
            peak['episodes'] = max(peak['episodes'], len(qa))
            peak['maintenance_lanes'] = max(peak['maintenance_lanes'], len(lanes))
            futures = set(qa) | set(lanes.values())
            if not futures:
                if stop_reason is None and (pending or ready or queued):
                    stop_reason = 'maintenance_unavailable'
                break
            finished, _ = wait(futures, timeout=.25, return_when=FIRST_COMPLETED)
            # Results are consumed by this one coordinator. Publication order
            # within each lane follows its queue, never concurrent graph writes.
            for future in finished:
                if future in qa:
                    ordinal, worker = qa.pop(future)
                    try:
                        row = future.result()
                    except Exception as error:
                        row = {'status': 'failed', 'ordinal': ordinal, 'episode_id': order[ordinal],
                               'error_type': type(error).__name__}
                    outcomes.append(row)
                    if row['status'] in {'window_pending', 'rate_limited', 'pending'}:
                        ready.append((ordinal, worker))
                    elif row['status'] in fatal:
                        stop_reason = 'failure'
                    elif row['status'] == 'busy':
                        stop_reason = stop_reason or 'busy'
                    emit(row, 'bootstrap')
                else:
                    lane = next(name for name, item in lanes.items() if item is future)
                    del lanes[lane]
                    try:
                        row = future.result()
                    except Exception as error:
                        row = {'status': 'failed', 'error_type': type(error).__name__}
                    maintenance[lane].append(row)
                    if row['status'] in fatal:
                        stop_reason = 'failure'
                    elif row['status'] in {'idle', 'disabled', 'background_capacity'}:
                        blocked_lanes.add(lane)
                    emit(row, lane)
    if callback_error is not None:
        raise callback_error
    saved = bootstrap.outcomes()
    counts = {key: sum(row['status'] == key for row in saved)
              for key in ('completed', 'deferred', 'failed', 'uncertain')}
    lanes = {lane: queue.counts() for lane, queue in queues.items()} if maintain else {}
    status = 'pending'
    if stop_reason == 'failure':
        status = 'failed'
    elif stop_reason == 'busy':
        status = 'busy'
    elif len(saved) == len(order):
        gaps = any(counts[key] for key in ('deferred', 'failed', 'uncertain'))
        status = 'completed_with_gaps' if gaps else 'complete'
        if any(value.get(s, 0) for value in lanes.values() for s in ('pending', 'running')):
            status = 'pending' if stop_reason in {'time_slice', 'stop_requested'} else 'maintenance_pending'
        elif any(value.get(s, 0) for value in lanes.values() for s in ('failed', 'uncertain', 'conflict', 'deferred', 'deferred_items')):
            status = 'completed_with_gaps'
        elif status in {'complete', 'completed_with_gaps'}:
            stop_reason = None
    return {'status': status, 'stop_reason': stop_reason, 'outcomes': outcomes,
        'progress': {'total': len(order), 'visited': len(saved), 'pending': len(order) - len(saved), **counts},
        'maintenance_is_independent': True, 'maintenance_counts': lanes, 'maintenance_outcomes': maintenance,
        'parallelism': {'workers': workers, 'maintenance_workers': 2 if maintain else 0,
                        'review_concurrency': min(workers, 32), 'backlog_limit_per_lane': backlog_limit, 'peak': peak}}
