"""Explicit configured composition for model navigation and reviewed L1 edits."""
from pathlib import Path
import math
from numbers import Real
import time

from .controller import build_controller
from .maintenance import ConfiguredModel, MaintenanceService, NavigationRepository
from packages.plugins.memory.local_settings import model_config_path


def discover_model_config(project_root):
    """Find an existing operator configuration without opening its contents."""
    config = model_config_path(project_root)
    return config if config.is_file() else None


def configured_runtime(model_config, state_path, artifact_root, *, identity_state=None,
                       maintenance_only=False, growth_config=None, domain='local'):
    """Return application keyword arguments; constructing it performs no inference.

    Callers scope state and artifacts to a domain and immutable source version.
    The exploration purpose explores, main_extraction proposes changes, and an
    independent main_review call approves them. Older three-purpose configs
    retain lightweight exploration; an explicit disabled purpose never falls back.
    """
    artifacts = Path(artifact_root)
    state = Path(state_path)
    from .concurrency import exploration_concurrency
    from packages.plugins.memory.src.tei_memory.model_config import exploration_purpose, load_model_config
    concurrency = exploration_concurrency() if not maintenance_only else None
    configuration = load_model_config(model_config)
    explorer = exploration_purpose(configuration) if not maintenance_only else None
    growth_settings = None
    if growth_config is not None:
        from .answer_runtime import growth_model_settings, growth_model_options
        growth_settings = growth_model_settings(growth_config)
        if growth_settings['model_config'] != Path(model_config).expanduser().resolve():
            raise ValueError('Runtime and answer growth must use the same explicit model configuration')
        if explorer and 'exploration' not in growth_settings['tokenizers']:
            raise ValueError('Growth-configured model retrieval requires an explicit exploration tokenizer')
    def options(purpose):
        return (growth_model_options(growth_settings, configuration, purpose,
                                     tokenizer_key='exploration' if purpose == explorer else purpose)
                if growth_settings is not None else {})
    models = {purpose: ConfiguredModel(model_config, purpose, artifacts / purpose, **options(purpose))
              for purpose in (*((explorer,) if explorer else ()), 'main_extraction', 'main_review')}
    state.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    artifacts.mkdir(mode=0o700, parents=True, exist_ok=True)
    artifacts.chmod(0o700)
    from .identity_constraints import IdentityConstraints
    constraints = IdentityConstraints(identity_state or state.parent / 'identity_constraints.sqlite')
    repository = NavigationRepository(state, identity_constraints=constraints)
    repository.path.chmod(0o600)
    from .evidence import EvidenceAdjudicator
    from .model_journal import model_identity
    from .answer_growth import _model_binding
    # Budget/tokenizer changes must not reuse an old unbounded evidence reply.
    # Growth journals already bind the same complete adapter policy.
    identity = _model_binding if growth_settings is not None else model_identity
    from .maintenance_queue import PersistentMaintenanceQueue, MaintenanceWorker
    queue = PersistentMaintenanceQueue(state.with_name('maintenance_issues.sqlite'))
    worker = MaintenanceWorker(queue, repository, models['main_extraction'], models['main_review'], constraints=constraints)
    result = {'policy': build_controller(models[explorer], concurrency=concurrency) if explorer else None,
            'navigation_repository': repository,
            'maintenance': MaintenanceService(repository, models['main_extraction'], models['main_review'], identity_constraints=constraints),
            'maintenance_queue': queue, 'maintenance_worker': worker,
            'adjudicator': (EvidenceAdjudicator(models['main_review'],
                model_identity=identity(models['main_review']),
                planner=models['main_extraction'], planner_identity=identity(models['main_extraction']),
                cache=artifacts / 'evidence_adjudications') if explorer else None),
            'execution_artifacts': artifacts / 'request_ledgers'}
    if growth_config is not None:
        from .answer_runtime import configured_growth
        growth = configured_growth(growth_config, state.parent / 'answer_growth', artifacts / 'answer_growth',
                                   navigation_repository=repository, domain=domain)
        result.update(growth['application'])
        if explorer:
            for model in models.values():
                model.training_receipts = artifacts / 'training_receipts'
        # The answer event carries navigation observations into the new L1
        # lane; do not also run the legacy observation-only mutation queue.
        result.update(maintenance=None, maintenance_queue=None, maintenance_worker=None)
    return result


def run_pending(application, *, max_issues=16, time_limit=600, clock=time.monotonic):
    """Drain persisted jobs once, with a separate bounded background budget.

    A fresh process opens the same navigation/queue paths to finish pending
    work. Completed negative steps and unknown interrupted dispatches retain the
    queue's fail-closed rules; this helper never resets or resubmits an issue.
    """
    if type(max_issues) is not int or not 1 <= max_issues <= 16:
        raise ValueError('max_issues must be an integer in 1..16')
    if (isinstance(time_limit, bool) or not isinstance(time_limit, Real)
            or not math.isfinite(time_limit) or not 0 < time_limit <= 600):
        raise ValueError('time_limit must be finite and in (0, 600]')
    deadline = clock() + time_limit
    outcomes, status = [], 'issue_limit'
    for _ in range(max_issues):
        remaining = deadline - clock()
        if remaining <= 0:
            status = 'time_limit'
            break
        outcome = application.run_maintenance_once(time_limit=remaining)
        outcomes.append(outcome)
        if outcome.get('stop_reason'):
            status = outcome['stop_reason']
            break
        if outcome.get('status') in {'idle', 'disabled', 'background_capacity'}:
            status = outcome['status']
            break
    counts = {kind: sum(value.get('status') == kind for value in outcomes)
              for kind in ('published', 'rejected', 'blocked', 'no_changes')}
    return {'status': status, 'processed': sum('issue_id' in value for value in outcomes),
            'outcomes': outcomes, 'published_issue_count': counts['published'],
            'rejected_issue_count': counts['rejected'], 'blocked_issue_count': counts['blocked'],
            'no_change_issue_count': counts['no_changes'], 'review_warning_count': counts['rejected']}
