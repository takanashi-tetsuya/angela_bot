"""Explicit composition and bounded command drivers for answer-based growth."""
from pathlib import Path
import tomllib
from time import monotonic as _bootstrap_clock

from .maintenance import ConfiguredModel, NavigationRepository
from .token_budget import TokenBudget, load_tokenizer


def growth_model_settings(config_path):
    """Read nonsecret budget/tokenizer bindings without creating any state."""
    path = Path(config_path).resolve()
    value = tomllib.loads(path.read_text(encoding='utf-8'))
    expected = ({'version', 'model_config', 'tokenizers'} if value.get('version') == 1 else
                {'version', 'model_config', 'tokenizers', 'budget_mode'})
    if (set(value) != expected or value['version'] not in (1, 2)
            or not isinstance(value['model_config'], str) or not value['model_config']):
        raise ValueError('Answer growth configuration needs version, model_config, tokenizers and v2 budget_mode')
    question_purpose = 'lightweight' if value['version'] == 1 else 'question_generation'
    budget_mode = value.get('budget_mode', 'strict_completion')
    if budget_mode not in ('strict_completion', 'visible_context'):
        raise ValueError('Unknown growth budget_mode')
    purposes = (question_purpose, 'main_extraction', 'main_review')
    if (not isinstance(value['tokenizers'], dict)
            or not set(purposes) <= set(value['tokenizers'])
            or set(value['tokenizers']) - set(purposes) - {'exploration'}):
        raise ValueError('Specify explicit tokenizers for the question, main_extraction and main_review purposes')
    if any(not isinstance(spec, str) or not spec for spec in value['tokenizers'].values()):
        raise ValueError('Tokenizer specifications must be nonempty text')
    model_config = (path.parent / value['model_config']).resolve()
    return {'path': path, 'model_config': model_config, 'question_purpose': question_purpose,
            'purposes': purposes, 'budget_mode': budget_mode, 'tokenizers': dict(value['tokenizers'])}


def growth_model_options(settings, config, purpose, *, tokenizer_key=None):
    """Bind the selected model to its own explicitly named tokenizer."""
    key = purpose if tokenizer_key is None else tokenizer_key
    if key not in settings['tokenizers']:
        raise ValueError(f'Growth-configured model retrieval requires an explicit {key} tokenizer')
    spec = settings['tokenizers'][key]
    if spec.startswith('hf:'):
        spec = 'hf:' + str((settings['path'].parent / spec[3:]).resolve())
    if purpose not in config['purposes']:
        raise ValueError(f'Model purpose {purpose} must be explicitly configured; fallback is forbidden')
    tokenizer = load_tokenizer(config['purposes'][purpose]['model'], spec)
    return {'token_budget': TokenBudget(mode=settings['budget_mode']), 'tokenizer': tokenizer}


def configured_growth(config_path, state_root, artifact_root, *, navigation_repository=None, domain='local'):
    """Construct independent lanes without making a model call or editing secrets.

    This small, nonsecret configuration selects an existing model configuration
    and explicit tokenizer bindings. It never silently changes a model purpose.
    """
    settings = growth_model_settings(config_path)
    path, model_config = settings['path'], settings['model_config']
    question_purpose = settings['question_purpose']
    from packages.plugins.memory.src.tei_memory.model_config import load_model_config
    config = load_model_config(model_config)
    if question_purpose not in config['purposes']:
        raise ValueError('Question generation purpose must be explicitly configured; fallback is forbidden')
    models = {}
    for purpose in settings['purposes']:
        models[purpose] = ConfiguredModel(model_config, purpose, Path(artifact_root) / purpose,
                                         **growth_model_options(settings, config, purpose))
    # Capability checks above finish before creating queues or claiming work.
    root = Path(state_root).resolve()
    artifacts = Path(artifact_root).resolve()
    if (root == artifacts or root.is_relative_to(artifacts) or artifacts.is_relative_to(root)
            or any(file.is_relative_to(directory) for file in (model_config, path) for directory in (root, artifacts))):
        raise ValueError('Answer state, artifacts and configuration must be separate')
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    import json
    binding_path = root / 'binding.json'
    binding = json.loads(binding_path.read_text()) if binding_path.exists() else None
    if binding is not None and (set(binding) != {'domain', 'navigation_repository'} or binding['domain'] != domain):
        raise ValueError('Answer state belongs to a different memory domain')
    from .answer_growth import AnswerEventStore, GrowthQueue, AnswerGrowthCoordinator
    from .answer_capture import AnswerCapture
    from .qa_navigation import QANavigationWorker
    from .association_maintenance import AssociationRepository, AssociationWorker
    repository = navigation_repository or NavigationRepository(
        binding['navigation_repository'] if binding else root / 'navigation.sqlite')
    expected = {'domain': domain, 'navigation_repository': str(repository.path.resolve())}
    if binding is not None and binding != expected:
        raise ValueError('Answer state belongs to a different navigation repository')
    if binding is None:
        from .model_journal import atomic_json
        atomic_json(binding_path, expected)
    association_repository = AssociationRepository(root / 'associations.sqlite')
    coordinator = AnswerGrowthCoordinator(AnswerEventStore(root / 'answers.sqlite'),
        GrowthQueue(root / 'l1_jobs.sqlite', lane='l1'),
        GrowthQueue(root / 'association_jobs.sqlite', lane='association'))
    workers = {'l1': QANavigationWorker(coordinator.l1_queue, repository,
                                      models['main_extraction'], models['main_review']),
               'association': AssociationWorker(coordinator.association_queue, association_repository,
                                      models['main_extraction'], models['main_review'])}
    return {'application': {'navigation_repository': repository,
                'association_repository': association_repository,
                'answer_capture': AnswerCapture(root / 'captures.sqlite', coordinator),
                'growth_workers': workers, 'domain': domain,
                'execution_artifacts': Path(artifact_root) / 'ledgers'},
            'coordinator': coordinator, 'models': models, 'state_root': root,
            'question_purpose': question_purpose}


def run_growth(application, lane, *, max_items=1, time_limit=600):
    if type(max_items) is not int or not 1 <= max_items <= 1000:
        raise ValueError('max_items must be in 1..1000')
    import math
    if isinstance(time_limit, bool) or not isinstance(time_limit, (float, int)) or not math.isfinite(time_limit) or time_limit <= 0:
        raise ValueError('time_limit must be positive and finite')
    import time
    deadline = time.monotonic() + time_limit
    results = []
    for _ in range(max_items):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        row = application.run_growth_once(lane, time_limit=min(600, remaining))
        results.append(row)
        if row.get('status') in {'idle', 'disabled', 'background_capacity'}:
            break
    return {'lane': lane, 'outcomes': results,
            'status': results[-1]['status'] if results else 'time_limit'}


def _episode_order(application):
    """Release block order, then source record order; never lexical Episode IDs."""
    if application._catalog is None:
        raise ValueError('Native stores require an explicit Episode order file')
    import json
    result = []
    for block, encoded in application._catalog.execute('SELECT block,metadata_json FROM blocks ORDER BY rowid'):
        metadata = json.loads(encoded)
        entries = [row for row in metadata.get('inventory', []) if row.get('output_kind') == 'episode']
        mapping = dict(application._catalog.execute(
            "SELECT original_id,global_id FROM row_ids WHERE block=? AND table_name='episodes'", (block,)))
        keys = {}
        for row in entries:
            if row['id'] not in mapping:
                continue
            start = row.get('start_record')
            if type(start) is not int:
                records = [ref.get('record') for ref in metadata.get('citations', {}).get(row['id'], [])]
                records = [r for r in records if type(r) is int]
                if not records:
                    raise ValueError('Episode lacks a verifiable source position; provide explicit order')
                start = min(records)
            keys[mapping[row['id']]] = start
        if set(keys) != set(mapping.values()):
            raise ValueError('Release source order does not cover every Episode')
        result.extend(sorted(keys, key=lambda identifier: (keys[identifier], identifier)))
    return result


def _bootstrap_candidate_concepts(application, store, episode, *, limit=2, catalog=None):
    """Bound extra missing-link hints to the Episode's own published block.

    Existing Association endpoints are always captured separately. This only
    chooses additional complete Concept records; name matching is not evidence.
    """
    graph = getattr(store, 'diffusion_graph', None)
    links = (graph.episode_associations.get(episode.id, ()) if graph is not None else
             (row for row in store.associations() if row.episode_id == episode.id))
    linked = {row.concept_id for row in links}
    if catalog is None:
        catalog = getattr(application, '_catalog', None)
    if catalog is not None:
        row = catalog.execute("SELECT block FROM row_ids WHERE table_name='episodes' AND global_id=?",
                              (episode.id,)).fetchone()
        if row is None:
            raise ValueError('Episode lacks its published source block')
        identifiers = [value[0] for value in catalog.execute(
            "SELECT global_id FROM row_ids WHERE table_name='concepts' AND block=?", (row[0],))]
        candidates = []
        for identifier in identifiers:
            try:
                candidates.append(store.get_concept(identifier))
            except KeyError:
                continue
        scope = 'same_published_block'
    else:
        candidates = [row for row in store.concepts() if row.source == episode.source]
        scope = 'same_native_source'
    candidates = sorted((row for row in candidates if row.id not in linked
        and row.name.strip() and row.name in episode.summary), key=lambda row: (-len(row.name), row.id))
    return {'selected_ids': [row.id for row in candidates[:limit]],
            'omitted_ids': [row.id for row in candidates[limit:]], 'scope': scope,
            'semantic_search_complete': False}


def run_bootstrap(application, growth, *, max_episodes=1, episode_order=None, maintain=True,
                  on_progress=None, max_seconds=None, stop_requested=None, retry_deferred=False, workers=1):
    """Resume questions and independent lanes, stopping at durable boundaries.

    max_seconds is an admission deadline, not a model interruption. Sequential
    work finishes both lanes for its window; parallel work drains already
    submitted window/lane tasks and retains new maintenance work as pending.
    Allow their bounded call budgets beyond the slice for external time limits.
    """
    if type(max_episodes) is not int or not 1 <= max_episodes <= 1000000:
        raise ValueError('max_episodes must be in 1..1000000')
    if stop_requested is not None and not callable(stop_requested):
        raise ValueError('stop_requested must be a callable')
    if type(retry_deferred) is not bool:
        raise ValueError('retry_deferred must be a boolean')
    if type(workers) is not int or not 1 <= workers <= 64:
        raise ValueError('workers must be in 1..64')
    import math
    if max_seconds is not None and (isinstance(max_seconds, bool) or not isinstance(max_seconds, (int, float))
            or not math.isfinite(max_seconds) or not 0 < max_seconds <= 79200):
        raise ValueError('max_seconds must be finite and in (0, 79200]')
    deadline = None if max_seconds is None else _bootstrap_clock() + max_seconds
    if workers > 1:
        from .bootstrap_parallel import run_parallel_bootstrap
        return run_parallel_bootstrap(application, growth, max_episodes=max_episodes,
            episode_order=episode_order, maintain=maintain, on_progress=on_progress,
            deadline=deadline, stop_requested=stop_requested, retry_deferred=retry_deferred,
            workers=workers, clock=_bootstrap_clock)
    stop_reason = None
    from .qa_bootstrap import EpisodeBootstrap
    from .contracts import RecallRequest, BudgetLimits
    from .execution import RequestExecution
    models = growth['models']
    order = _episode_order(application) if episode_order is None else episode_order
    question_purpose = growth.get('question_purpose', 'lightweight')
    bootstrap = EpisodeBootstrap(growth['state_root'] / 'bootstrap.sqlite', models[question_purpose],
        models['main_extraction'], growth['coordinator'],
        episode_order=order)
    from .answer_capture import source_locator
    def locators(store, episode, concepts):
        result = {'release_binding': dict(application.release_binding)}
        for table, kind, rows in (('episodes', 'episode', (episode,)), ('concepts', 'concept', concepts)):
            for item in rows:
                provenance = application._provenance(table, item.id)
                citations = (provenance or {}).get('metadata', {}).get('citations', {})
                original = (provenance or {}).get('original_id')
                result[kind + ':' + item.id] = source_locator(provenance,
                    {original: citations.get(original, [])} if isinstance(citations, dict) else {},
                    [provenance['block']] if provenance else [])
        return result
    bootstrap.source_locator = locators
    bootstrap.candidate_concepts = lambda store, episode: _bootstrap_candidate_concepts(application, store, episode)
    outcomes = []
    maintenance_outcomes = {'l1': [], 'association': []}
    def maintain_once():
        nonlocal stop_reason
        # Each invocation has its own model budget, queue and commit. Always
        # attempt both lanes, including when one lane raises or rejects work.
        pending_lanes = ['l1', 'association']
        while pending_lanes:
            next_lanes = []
            for lane in pending_lanes:
                try:
                    outcome = application.run_growth_once(lane)
                except Exception as error:
                    outcome = {'status': 'failed', 'error_type': type(error).__name__}
                maintenance_outcomes[lane].append(outcome)
                if outcome.get('status') in {'pending', 'window_pending', 'rate_limited'}:
                    next_lanes.append(lane)
            if not next_lanes:
                break
            if stop_requested is not None and stop_requested():
                stop_reason = 'stop_requested'
                break
            if deadline is not None and _bootstrap_clock() >= deadline:
                stop_reason = 'time_slice'
                break
            pending_lanes = next_lanes
    completed_episodes = 0
    while completed_episodes < max_episodes:
        if stop_requested is not None and stop_requested():
            stop_reason = 'stop_requested'
            break
        if deadline is not None and _bootstrap_clock() >= deadline:
            stop_reason = 'time_slice'
            break
        request = RecallRequest('Initialize one Episode', budget=BudgetLimits(
            time_seconds=600, model_calls=2, per_request_concurrency=1))
        execution = RequestExecution(request)
        with application._lease(execution) as (base, catalog), execution.activate():
            snapshot = application._navigation_repository.snapshot(base, base_version=application.snapshot_version)
            execution.training_provenance = {'domain': application.domain,
                'base_version': application.snapshot_version, 'scopes': None,
                'navigation_revision': snapshot.version, 'association_revision': 0}
            row = bootstrap.run_once(base.immutable_base, base_version=application.snapshot_version,
                domain=application.domain, navigation_revision=snapshot.version,
                association_revision=0, **({'retry_deferred': True} if retry_deferred else {})) or {'status': 'complete'}
        outcomes.append(row)
        if maintain and row.get('event_id'):
            maintain_once()
        if row.get('status') not in {'window_pending', 'rate_limited', 'pending'}:
            completed_episodes += 1
        if on_progress is not None:
            on_progress({'ordinal': row.get('ordinal'), 'episode_id': row.get('episode_id'),
                'status': row.get('status'), 'event_id': row.get('event_id'),
                **({'window': row['window']} if 'window' in row else {}),
                'total_episodes': len(order), 'maintenance_outcomes': {
                    lane: values[-1] if values else None for lane, values in maintenance_outcomes.items()}})
        if row.get('status') in {'complete', 'idle', 'busy', 'uncertain', 'failed'}:
            break
    saved = bootstrap.outcomes()
    counts = {key: sum(row['status'] == key for row in saved)
              for key in ('completed', 'deferred', 'failed', 'uncertain')}
    if outcomes and outcomes[-1]['status'] == 'busy':
        status = 'busy'
    elif len(saved) == len(order):
        status = 'completed_with_gaps' if any(counts[key] for key in ('deferred', 'failed', 'uncertain')) else 'complete'
    else:
        status = 'pending'
    if maintain:
        growth['coordinator'].reconcile()
        # Resume outstanding maintenance even when all questions were already
        # generated by a previous invocation. This does not re-ask Episodes.
        lane_queues = (('l1', growth['coordinator'].l1_queue),
                       ('association', growth['coordinator'].association_queue))
        def drain_once(lane, queue):
            pending = queue.counts()
            if not (pending.get('pending', 0) or pending.get('running', 0)):
                return False
            try:
                outcome = application.run_growth_once(lane)
            except Exception as error:
                outcome = {'status': 'failed', 'error_type': type(error).__name__}
            maintenance_outcomes[lane].append(outcome)
            return outcome['status'] not in {'idle', 'disabled', 'background_capacity'}
        if deadline is None and stop_requested is None:
            for lane, queue in lane_queues:
                for _ in range(min(max_episodes, 1000)):
                    if not drain_once(lane, queue):
                        break
        else:
            blocked = set()
            for _ in range(min(max_episodes, 1000)):
                if stop_requested is not None and stop_requested():
                    stop_reason = 'stop_requested'
                    break
                if deadline is not None and _bootstrap_clock() >= deadline:
                    if any(queue.counts().get(key, 0) for _, queue in lane_queues for key in ('pending', 'running')):
                        stop_reason = 'time_slice'
                    break
                worked = False
                # A round begun before the deadline finishes both lanes. No
                # further round/claim starts after the time slice expires.
                for lane, queue in lane_queues:
                    if lane not in blocked:
                        if drain_once(lane, queue):
                            worked = True
                        else:
                            blocked.add(lane)
                if not worked:
                    break
        lanes = {lane: queue.counts() for lane, queue in (
            ('l1', growth['coordinator'].l1_queue), ('association', growth['coordinator'].association_queue))}
        if status in {'complete', 'completed_with_gaps'}:
            if any(values.get(key, 0) for values in lanes.values() for key in ('pending', 'running')):
                status = 'maintenance_pending'
            elif any(values.get(key, 0) for values in lanes.values() for key in (
                    'failed', 'deferred', 'deferred_items', 'uncertain', 'conflict')):
                status = 'completed_with_gaps'
    else:
        lanes = {}
    if status in {'complete', 'completed_with_gaps'}:
        stop_reason = None
    elif stop_reason in {'time_slice', 'stop_requested'} and status == 'maintenance_pending':
        status = 'pending'
    return {'outcomes': outcomes, 'status': status, 'stop_reason': stop_reason, 'progress': {
        'total': len(order), 'visited': len(saved), 'pending': len(order) - len(saved), **counts},
        'maintenance_is_independent': True, 'maintenance_counts': lanes,
        'maintenance_outcomes': maintenance_outcomes}
