"""Resumable extraction -> native memory -> reviewed L1 -> deployable release."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
from pathlib import Path
import threading

from .model_journal import ModelJournal, atomic_json, digest, model_identity


def _sha(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


@contextmanager
def _lock(root):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / '.prepare.lock').open('a+b') as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError('Memory preparation is already running in this work directory') from error
        yield


def _extraction_preflight(state):
    """Cheap declared coverage only; never authorizes a model call/publication."""
    total, blocks = state.get('total'), state.get('blocks')
    if (type(total) is not int or total < 1 or not isinstance(blocks, dict) or len(blocks) != total
            or state.get('status') not in {'completed', 'awaiting_concept_merge'}):
        raise ValueError('Extraction is not complete; no index model calls or release publication allowed')
    empty = []
    for identifier, receipt in blocks.items():
        if not isinstance(identifier, str) or not identifier or not isinstance(receipt, dict):
            raise ValueError('Extraction requires named block receipts')
        if receipt.get('status') == 'completed':
            continue
        if receipt.get('status') != 'skipped' or receipt.get('reason') != 'empty_source':
            raise ValueError('Unresolved or manually skipped blocks prevent complete memory preparation')
        empty.append(identifier)
    return sorted(empty)


def _extraction_complete(workflow, state):
    _extraction_preflight(state)
    from .source_receipts import verify_extraction_receipts
    return verify_extraction_receipts(Path(workflow), state)


def _assert_source_state(path, expected):
    if _sha(path) != expected:
        raise ValueError('Extraction workflow state SHA changed from preparation fingerprint')


class _SourceBoundJournal:
    """Bind each dispatch/replay to the same source-state fingerprint.

    The journal persists a completed raw reply before the post-call check. A
    racing source-state change cannot discard it or permit a semantic reroll.
    These fixed-memory state hashes never reconstruct the original source.
    """
    def __init__(self, journal, state_path, expected_sha256):
        self.journal, self.state_path, self.expected_sha256 = journal, state_path, expected_sha256

    def __getattr__(self, name):
        return getattr(self.journal, name)

    def request(self, payload):
        _assert_source_state(self.state_path, self.expected_sha256)
        output = self.journal.request(payload)
        _assert_source_state(self.state_path, self.expected_sha256)
        return output

    def has_result(self, payload):
        _assert_source_state(self.state_path, self.expected_sha256)
        found = self.journal.has_result(payload)
        _assert_source_state(self.state_path, self.expected_sha256)
        return found


def _paths(workflow, output, workdir):
    for path in (output, workdir):
        if path == workflow or path.is_relative_to(workflow) or workflow.is_relative_to(path):
            raise ValueError('Release and preparation work directory must be separate from extraction')
    if output == workdir or output.is_relative_to(workdir) or workdir.is_relative_to(output):
        raise ValueError('Release and preparation work directory must be separate')


def _verified_release(output, binding, expected_manifest_sha256=None):
    if expected_manifest_sha256 is not None and _sha(output / 'manifest.json') != expected_manifest_sha256:
        raise ValueError('Completed release manifest changed')
    manifest = json.loads((output / 'manifest.json').read_bytes())
    if manifest.get('preparation_fingerprint') != binding:
        raise ValueError('Existing release does not belong to this preparation workflow')
    for name, expected in manifest['files'].items():
        if Path(name).name != name or _sha(output / name) != expected:
            raise ValueError('Completed release file binding mismatch')
    from .application import MemoryApplication
    app = MemoryApplication(output)
    app.close()
    return manifest


def create_recovery_workflow(original, recovered, output):
    """Publish a source-verified union without editing either producer workflow."""
    from copy import deepcopy
    from .source_receipts import CACHE_PROFILE, PRODUCT_PROFILE, RECOVERY_PROFILE, verify_extraction_receipts
    original, recovered, output = (Path(path).expanduser().resolve()
                                    for path in (original, recovered, output))
    if any(left == right or left.is_relative_to(right) or right.is_relative_to(left)
           for left, right in ((original, recovered), (original, output), (recovered, output))):
        raise ValueError('Original, recovered, and union workflows must be separate')
    original_path, recovered_path = original / 'state.json', recovered / 'state.json'
    source, repairs = json.loads(original_path.read_bytes()), json.loads(recovered_path.read_bytes())
    if source.get('profile') != CACHE_PROFILE or repairs.get('profile') != PRODUCT_PROFILE:
        raise ValueError('Recovery union requires original cache and standalone reviewed products')
    if repairs.get('status') != 'completed':
        raise ValueError('All replacement products must complete before creating the full union')
    unresolved = {key for key, row in source['blocks'].items()
                  if row.get('status') != 'completed'
                  and (row.get('status'), row.get('reason')) != ('skipped', 'empty_source')}
    if not unresolved or unresolved != set(repairs['blocks']):
        raise ValueError('Recovery must replace every and only originally unresolved block')
    blocks = {}
    for key, original_receipt in source['blocks'].items():
        receipt = deepcopy(repairs['blocks'][key] if key in unresolved else original_receipt)
        if receipt.get('status') == 'completed':
            if key in unresolved or 'legacy_path' not in receipt:
                root = recovered if key in unresolved else original
                receipt['legacy_path'] = str((root / receipt.pop('output')).resolve())
        blocks[key] = receipt
    state = {'profile': RECOVERY_PROFILE, 'status': 'completed', 'success': True,
             'source_workflow': str(original), 'source_state_sha256': _sha(original_path),
             'recovery_workflow': str(recovered), 'recovery_state_sha256': _sha(recovered_path),
             'total': source['total'], 'blocks': blocks, 'recovered_ids': sorted(unresolved)}
    with _lock(output):
        destination = output / 'state.json'
        if destination.exists() and json.loads(destination.read_bytes()) != state:
            raise ValueError('Existing union belongs to different immutable source states')
        empty = verify_extraction_receipts(output, state)
        if not destination.exists():
            atomic_json(destination, state)
    return {'success': True, 'workflow': str(output), 'total': state['total'],
            'published_products': sum(row['status'] == 'completed' for row in blocks.values()),
            'verified_empty_ids': empty, 'recovered_ids': state['recovered_ids']}


def prepare_workflow(workflow, output, workdir, *, model_config=None, main_extraction=None,
                     main_review=None, model_identities=None, pointer=None,
                     action_workers=None, validation_profile="published_l2", packet_profile=None):
    """Use the extraction logger throughout preparation and publication."""
    from .build_settings import build_workers
    from .build_execution import model_build_scope
    action_workers = build_workers(action_workers)
    from packages.plugins.memory.src.tei_memory.log import event, logging_session_if_needed
    actual_transport = main_extraction is None and main_review is None
    if main_extraction is None or main_review is None:
        if not actual_transport or model_config is None:
            raise ValueError('Supply a model configuration or both independent index model backends')
        from packages.plugins.memory.src.tei_memory.model_config import exploration_purpose, load_model_config
        configuration = load_model_config(model_config)
        purpose = exploration_purpose(configuration)
        if not configuration['purposes'][purpose]['enabled']:
            raise ValueError(f'Complete memory preparation requires the {purpose} retrieval model')
    workdir_path = Path(workdir).expanduser().resolve()
    workflow_path = Path(workflow).expanduser().resolve()
    _paths(workflow_path, Path(output).expanduser().resolve(), workdir_path)
    log_path = workflow_path.with_name(workflow_path.name + '.runtime.log')
    if model_config is not None and log_path.resolve() == Path(model_config).expanduser().resolve():
        raise ValueError('Operational log must be separate from model configuration')
    workdir_path.mkdir(mode=0o700, parents=True, exist_ok=True)
    with logging_session_if_needed(log_path):
        event('pipeline.stage', layer='L1', stage='preparation', status='running')
        try:
            with model_build_scope(action_workers, workdir_path, model_config, enabled=actual_transport):
                result = _prepare_workflow(workflow, output, workdir, model_config=model_config,
                    main_extraction=main_extraction, main_review=main_review, model_identities=model_identities,
                    pointer=pointer, action_workers=action_workers,
                    validation_profile=validation_profile, packet_profile=packet_profile)
        except BaseException as error:
            event('pipeline.stage', layer='L1', stage='preparation',
                  status='interrupted' if isinstance(error, KeyboardInterrupt) else 'failed',
                  error_type=type(error).__name__)
            raise
        event('pipeline.stage', layer='L1', stage='completed', status='completed')
        return result


def _prepare_workflow(workflow, output, workdir, *, model_config=None, main_extraction=None,
                     main_review=None, model_identities=None, pointer=None,
                     action_workers=1, validation_profile="published_l2", packet_profile=None):
    """Complete an already-verified extraction without rerunning extraction.

    An interrupted build may reconstruct its temporary SQLite copy; all completed
    model replies replay from source+provider+prompt-bound journals. Original
    receipts and databases are only read. An existing complete release is reused.
    """
    from .published_l2 import validation_profile as checked_profile, published_l2_preflight, check_version_bindings, REQUIRED_FILES, product_directory
    checked_profile(validation_profile)
    if packet_profile is None:
        packet_profile = 'published_l2_facts' if validation_profile == 'published_l2' else 'source_grounded'
    if packet_profile not in {'source_grounded', 'published_l2_facts'}:
        raise ValueError('Unknown L1 packet_profile')
    if type(action_workers) is not int or not 1 <= action_workers <= 128:
        raise ValueError('action_workers must be an integer in 1..128')
    workflow, output, workdir = (Path(path).expanduser().resolve() for path in (workflow, output, workdir))
    _paths(workflow, output, workdir)
    pointer_location = None
    if pointer is not None:
        supplied_pointer = Path(pointer).expanduser()
        pointer_location = supplied_pointer.parent.resolve() / supplied_pointer.name
        if pointer_location == workflow or pointer_location.is_relative_to(workflow):
            raise ValueError('Activation pointer must be outside original extraction')
    extraction_path = workflow / 'state.json'
    source_snapshot = extraction_path.read_bytes()
    source_state_sha256 = hashlib.sha256(source_snapshot).hexdigest()
    extraction_state = json.loads(source_snapshot)
    # The publisher owns the one complete source reconstruction before any
    # index call. These declared IDs only bind the cheap preparation contract.
    empty = _extraction_preflight(extraction_state)
    for receipt in extraction_state['blocks'].values():
        if receipt.get('status') != 'completed':
            continue
        source = Path(receipt['legacy_path']).resolve() if 'legacy_path' in receipt else (workflow / receipt['output']).resolve()
        if any(path == source or path.is_relative_to(source) or source.is_relative_to(path)
               for path in (output, workdir)):
            raise ValueError('Release and preparation work directory overlap an original product')
        if pointer_location is not None and (pointer_location == source or pointer_location.is_relative_to(source)):
            raise ValueError('Activation pointer must be outside original products')
    if main_extraction is None or main_review is None:
        if main_extraction is not None or main_review is not None or model_config is None:
            raise ValueError('Supply a model configuration or both independent index model backends')
        from .maintenance import ConfiguredModel
        from packages.plugins.memory.src.tei_memory.model_config import exploration_purpose, load_model_config
        config = load_model_config(model_config)
        purpose = exploration_purpose(config)
        if not config['purposes'][purpose]['enabled']:
            raise ValueError(f'Complete memory preparation requires the {purpose} retrieval model')
        main_extraction = ConfiguredModel(model_config, 'main_extraction', workdir / 'models/main_extraction')
        main_review = ConfiguredModel(model_config, 'main_review', workdir / 'models/main_review')
    models = {'main_extraction': main_extraction, 'main_review': main_review}
    identities = model_identities or {name: model_identity(model) for name, model in models.items()}
    # Code identities fail closed when schemas, matching or source contracts change.
    contracts = {path.name: _sha(path) for path in Path(__file__).parent.glob('*.py')}
    configuration = {'source_state_sha256': source_state_sha256, 'workflow': str(workflow),
                     'output': str(output), 'models': identities, 'contracts': contracts,
                     'empty_source_blocks': empty, 'action_workers': action_workers,
                     'validation_profile': validation_profile, 'packet_profile': packet_profile}
    binding = digest(configuration)
    _assert_source_state(extraction_path, source_state_sha256)
    with _lock(workdir):
        path = workdir / 'state.json'
        if path.exists():
            state = json.loads(path.read_bytes())
            if state.get('fingerprint') != binding:
                raise ValueError('Memory preparation source/model/contract fingerprint mismatch')
        else:
            state = {'version': 1, 'fingerprint': binding, 'configuration': configuration,
                     'status': 'running', 'current_stage': 'l2_import', 'models_called': 0, 'models_reused': 0}
        from packages.plugins.memory.src.tei_memory.log import active_log_path
        if active_log_path() is not None:
            atomic_json(workdir / 'runtime_log_reference.json', {'path': str(active_log_path())})
        result_lock = threading.RLock()
        def save_stage(stage):
            with result_lock:
                state.update(current_stage=stage, status='completed' if stage == 'completed' else 'running')
                atomic_json(path, state)
            from packages.plugins.memory.src.tei_memory.log import event
            event('memory.prepare', phase=stage)
            event('pipeline.stage', layer='L1', stage=stage,
                  status='completed' if stage == 'completed' else 'running')
        def model_result(value):
            with result_lock:
                counter = 'models_reused' if value['reused'] else 'models_called'
                state[counter] = state.get(counter, 0) + 1
                state['last_model_task'] = value['task']
                atomic_json(path, state)
            from packages.plugins.memory.src.tei_memory.log import event
            event('memory.index_model', phase=value['task'], purpose=value['purpose'], reused=value['reused'])
        save_stage('l2_import')
        try:
            if output.exists():
                _assert_source_state(extraction_path, source_state_sha256)
                if validation_profile == 'source_replay':
                    if _extraction_complete(workflow, extraction_state) != empty:
                        raise ValueError('Empty-source coverage differs from preparation fingerprint')
                else:
                    basic = published_l2_preflight(workflow, extraction_state)
                    check_version_bindings(basic['version_bindings'])
                    for receipt in extraction_state['blocks'].values():
                        if receipt['status'] == 'completed':
                            directory = product_directory(workflow, receipt)
                            if any(_sha(directory / name) != receipt['files'][name] for name in REQUIRED_FILES):
                                raise ValueError('Published L2 necessary input file changed')
                _assert_source_state(extraction_path, source_state_sha256)
                manifest = _verified_release(output, binding, state.get('release_manifest_sha256'))
            else:
                journals = {name: _SourceBoundJournal(
                                ModelJournal(model, workdir / 'journal' / name,
                                             identity=identities[name], on_result=model_result,
                                             result_lock=result_lock),
                                extraction_path, source_state_sha256)
                            for name, model in models.items()}
                output.parent.mkdir(parents=True, exist_ok=True)
                from .publication import publish_workflow
                manifest = publish_workflow(workflow, output, build_l1=True,
                    main_extraction=journals['main_extraction'], main_review=journals['main_review'],
                    automatic_relations=True,
                    preparation_fingerprint=binding, on_stage=save_stage, require_complete=True,
                    action_workers=action_workers, expected_source_state_sha256=source_state_sha256,
                    validation_profile=validation_profile, packet_profile=packet_profile)
            _assert_source_state(extraction_path, source_state_sha256)
            if pointer is not None:
                save_stage('activation')
                from .releases import activate_release
                activation = activate_release(output, pointer)
                state['activation'] = activation
            state['release'] = str(output)
            state['release_manifest_sha256'] = _sha(output / 'manifest.json')
            save_stage('completed')
        except BaseException as error:
            with result_lock:
                state.update(status='interrupted' if isinstance(error, KeyboardInterrupt) else 'failed',
                             error_type=type(error).__name__)
                atomic_json(path, state)
            raise
    return {'success': True, 'release': str(output), 'state': state, 'manifest': manifest}


def import_corpus(source, cache, extraction, output, workdir, *, model_config, workers=32,
                  index_workers=None, pointer=None, **options):
    """One existing extraction log/session spans the complete L2 -> L1 run."""
    from packages.plugins.memory.src.tei_memory.log import event, logging_session_if_needed
    from .build_settings import build_workers
    from .build_execution import model_build_scope
    from packages.plugins.memory.src.tei_memory.model_config import exploration_purpose, load_model_config
    index_workers = build_workers(index_workers)
    extraction_path = Path(extraction).expanduser().resolve()
    _paths(extraction_path, Path(output).expanduser().resolve(), Path(workdir).expanduser().resolve())
    log_path = extraction_path.with_name(extraction_path.name + '.runtime.log')
    protected = [Path(source).expanduser().resolve(), Path(model_config).expanduser().resolve()]
    if log_path.resolve() in protected:
        raise ValueError('Operational log must be separate from source and model configuration')
    configuration = load_model_config(model_config)
    purpose = exploration_purpose(configuration)
    if not configuration['purposes'][purpose]['enabled']:
        raise ValueError(f'Complete memory import requires the {purpose} retrieval model')
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with logging_session_if_needed(log_path):
        event('pipeline.start', layers='L2,L1', extraction_workers=workers, index_workers=index_workers)
        try:
            with model_build_scope(index_workers, workdir, model_config):
                result = _import_corpus(source, cache, extraction, output, workdir,
                    model_config=model_config, workers=workers, index_workers=index_workers,
                    pointer=pointer, **options)
        except BaseException as error:
            event('pipeline.stop', status='interrupted' if isinstance(error, KeyboardInterrupt) else 'failed',
                  error_type=type(error).__name__)
            raise
        event('pipeline.stop', status='completed' if result['success'] else result.get('extraction_status', 'blocked'))
        return result


def _import_corpus(source, cache, extraction, output, workdir, *, model_config, workers=32,
                  index_workers=1, pointer=None, **options):
    """Single execution path: verified extraction automatically advances to L1.

    This entry is invoked explicitly. It never starts or resumes any other
    existing corpus job merely because the development agent is running.
    """
    from packages.plugins.memory.src.tei_memory.block_cache import run_cached_import
    from packages.plugins.memory.src.tei_memory.model_config import exploration_purpose, load_model_config
    config = load_model_config(model_config)
    _paths(Path(extraction).resolve(), Path(output).resolve(), Path(workdir).resolve())
    purpose = exploration_purpose(config)
    if not config['purposes'][purpose]['enabled']:
        raise ValueError(f'Complete memory import requires the {purpose} retrieval model')
    from packages.plugins.memory.src.tei_memory.log import event
    event('pipeline.stage', layer='L2', stage='extraction', status='running')
    state = run_cached_import(source, cache, extraction, workers=workers, model_config=config, **options)
    if (state.get('status') not in {'completed', 'awaiting_concept_merge'}
            or type(state.get('total')) is not int or len(state.get('blocks', {})) != state['total']
            or any(row.get('status') != 'completed' and (row.get('status'), row.get('reason')) != ('skipped', 'empty_source')
                   for row in state.get('blocks', {}).values())):
        return {'success': False, 'current_stage': 'extraction', 'extraction_status': state['status']}
    return prepare_workflow(extraction, output, workdir, model_config=model_config,
                            pointer=pointer, action_workers=index_workers)
