"""Immutable structural-block preparation and resumable, bounded execution."""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager, closing
from contextvars import copy_context
from copy import deepcopy
import fcntl
import hashlib
import json
import logging
import time
import traceback
import os
from pathlib import Path
import signal
import sqlite3
import threading

from lxml import etree

from .chapter_pipeline import _section_document, chapter_scopes, run_section
from .corpus_import import (_OPTIONS, _children, _load_json, _reject_dtd, _sha256,
                            _signature, _write_json)
from .import_workflow import _configuration
from .log import event, context
from .natural_source import verify_source_snapshot
from .source import read_tei
from .single_pipeline import validate_payload, _proposal
from .alias_publication import LEGACY_POLICY, candidate_alias_policy, load_publication_payload, producer_policy
from .extraction import materialize
from .primary_source import PRIMARY_SOURCE_PROFILE

PROFILE = 'tei-block-cache-v1'


class _CacheIntegrityError(ValueError):
    pass


@contextmanager
def _lock(root, name):
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    with (root / name).open('a') as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError('Block cache/import is locked by another process') from error
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def _encoded(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')) + '\n').encode()


def _immutable(path, data):
    if path.exists():
        if path.read_bytes() != data:
            raise ValueError('Immutable cache file differs: ' + str(path))
        return
    temporary = path.with_name(path.name + '.tmp')
    with temporary.open('wb') as stream:
        os.chmod(temporary, 0o600)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def _inside(root, relative):
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError('Cache path escapes its root')
    return path


def _empty_source(document):
    return all(not text.strip() for row in document['records']
               for text in row['languages'].values())


def _block(root, entry):
    path = _inside(root, entry['path'])
    if _sha256(path) != entry['sha256']:
        raise ValueError('Cached block hash mismatch: ' + entry['id'])
    child = _inside(root, entry['child_path'])
    if _sha256(child) != entry['child_sha256']:
        raise ValueError('Cached source child hash mismatch: ' + entry['id'])
    document = _load_json(path)
    if (Path(document['source']['tei_path']).resolve() != child
            or document['source']['tei_sha256'] != entry['child_sha256']
            or document['chapter_scope']['id'] != entry['chapter']):
        raise ValueError('Cached block source binding mismatch')
    verify_source_snapshot(document)
    if entry.get('empty_source', False) != _empty_source(document):
        raise ValueError('Cached block empty_source mismatch')
    return document


def _prepare(source, root, target_tokens, request_max_chars, stop_event):
    signature = _signature(source)
    source_sha = _sha256(source)
    if _signature(source) != signature:
        raise ValueError('Source changed while hashing')
    options = {'target_tokens': target_tokens, 'request_max_chars': request_max_chars}
    path = root / 'manifest.json'
    if path.exists():
        manifest = _load_json(path)
        if (manifest.get('profile') != PROFILE or manifest.get('source_sha256') != source_sha
                or manifest.get('source') != str(source) or manifest.get('options') != options):
            raise ValueError('Cache source/options fingerprint mismatch')
        if manifest.get('status') not in {'planning', 'completed'}:
            raise ValueError('Invalid cache preparation status')
    else:
        manifest = {'profile': PROFILE, 'status': 'planning', 'source': str(source),
                    'source_sha256': source_sha, 'options': options,
                    'children': [], 'blocks': [], 'total': None}
        _write_json(path, manifest)
    for child in manifest['children']:
        if _sha256(_inside(root, child['path'])) != child['sha256']:
            raise ValueError('Cached source child hash mismatch')
    for entry in manifest['blocks']:
        _block(root, entry)
    if manifest['status'] == 'completed':
        if manifest['total'] != len(manifest['blocks']):
            raise ValueError('Cache total mismatch')
        return manifest
    for name in ('sources', 'blocks'):
        (root / name).mkdir(mode=0o700, exist_ok=True)
    event('cache.prepare', phase='planning', total=None, blocks=len(manifest['blocks']))
    _reject_dtd(source)
    seen = 0
    block_index = 0
    with closing(_children(source)) as children:
        for ordinal, child in enumerate(children):
            if stop_event is not None and stop_event.is_set():
                return manifest
            seen += 1
            relative = f'sources/{ordinal:06d}.tei.xml'
            payload = etree.tostring(child, encoding='UTF-8', xml_declaration=True, with_tail=False)
            child_sha = hashlib.sha256(payload).hexdigest()
            child_entry = {'ordinal': ordinal, 'path': relative, 'sha256': child_sha}
            _immutable(root / relative, payload)
            if ordinal < len(manifest['children']):
                if manifest['children'][ordinal] != child_entry:
                    raise ValueError('Resumed child plan differs')
                block_index += sum(entry['ordinal'] == ordinal for entry in manifest['blocks'])
                continue
            document = read_tei(root / relative)
            scopes = chapter_scopes(document, target_tokens=target_tokens)
            for scope in scopes:
                identifier = f'{ordinal:06d}-{scope["id"]}'
                # Scope identifiers originate in the structural planner, not XML labels.
                if Path(identifier).name != identifier:
                    raise ValueError('Unsafe chapter identifier')
                block_relative = f'blocks/{identifier}.json'
                section = _section_document(document, scope)
                data = _encoded(section)
                entry = {'id': identifier, 'ordinal': ordinal, 'chapter': scope['id'],
                         'path': block_relative, 'sha256': hashlib.sha256(data).hexdigest(),
                         'child_path': relative, 'child_sha256': child_sha,
                         'empty_source': _empty_source(section)}
                _immutable(root / block_relative, data)
                if block_index < len(manifest['blocks']):
                    if manifest['blocks'][block_index] != entry:
                        raise ValueError('Resumed block plan differs')
                else:
                    manifest['blocks'].append(entry)
                block_index += 1
            if ordinal < len(manifest['children']):
                if manifest['children'][ordinal] != child_entry:
                    raise ValueError('Resumed child plan differs')
            else:
                manifest['children'].append(child_entry)
            _write_json(path, manifest)
            event('cache.prepare', phase='planning', child=ordinal, blocks=block_index, total=None)
    if _signature(source) != signature or _sha256(source) != source_sha:
        raise ValueError('Source changed during cache preparation')
    if seen != len(manifest['children']) or block_index != len(manifest['blocks']) or not block_index:
        raise ValueError('Incomplete or empty cache plan')
    manifest.update(status='completed', total=block_index)
    _write_json(path, manifest)
    event('cache.prepare', phase='completed', total=block_index)
    return manifest


def prepare_cache(source, cache_root, target_tokens=8000, request_max_chars=262144, *, stop_event=None):
    """Prepare every full structural section before any paid execution begins."""
    source, root = Path(source).resolve(), Path(cache_root).resolve()
    if source.is_relative_to(root):
        raise ValueError('Authority source must be outside cache')
    if type(target_tokens) is not int or target_tokens < 1:
        raise ValueError('target_tokens must be positive')
    if type(request_max_chars) is not int or request_max_chars < 1:
        raise ValueError('request_max_chars must be positive')
    with _lock(root, '.cache.lock'):
        return _prepare(source, root, target_tokens, request_max_chars, stop_event)


@contextmanager
def _signals(stop):
    previous = {}
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.getsignal(sig)
            signal.signal(sig, lambda *_: stop.set())
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _files(directory):
    return {str(path.relative_to(directory)): _sha256(path)
            for path in sorted(directory.rglob('*')) if path.is_file()}


def _canonical_memory(memory):
    return {key: sorted(value, key=lambda row: row['id']) if isinstance(value, list) else value
            for key, value in memory.items()}


def _verify_product(directory, document, *, relocated=False):
    report = _load_json(directory / 'report.json')
    if report.get('success') is not True or report.get('memory_published') is not True:
        raise ValueError('Block is not successfully published')
    snapshot = _load_json(directory / 'source_document.json')
    expected = deepcopy(document)
    if relocated:
        expected['source']['tei_path'] = snapshot['source']['tei_path']
    if snapshot != expected:
        raise ValueError('Published source snapshot differs from cached block')
    verify_source_snapshot(snapshot)
    for name in ('product.json', 'persisted_memory.json', 'memory.sqlite'):
        if not (directory / name).is_file():
            raise ValueError('Published product missing: ' + name)
    product = _load_json(directory / 'product.json')
    persisted = _load_json(directory / 'persisted_memory.json')
    if _canonical_memory(product['memory']) != _canonical_memory(persisted):
        raise ValueError('Published product and persisted memory differ')
    with closing(sqlite3.connect((directory / 'memory.sqlite').resolve().as_uri() + '?mode=ro', uri=True)) as db:
        if (db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]
                or db.execute('PRAGMA foreign_key_check').fetchall()):
            raise ValueError('Published SQLite integrity check failed')
        db.row_factory = sqlite3.Row
        exported = {'format_version': 1}
        for table in ('index_nodes', 'exploration_edges', 'concepts', 'episodes', 'associations', 'hardlinks'):
            exported[table] = [dict(row) for row in db.execute(f'SELECT * FROM {table} ORDER BY id')]
        if _canonical_memory(exported) != _canonical_memory(persisted):
            raise ValueError('Published SQLite differs from persisted memory')


def _legacy_success(legacy, entry):
    parent = _inside(legacy, f"documents/{entry['ordinal']:06d}")
    chapter = _inside(legacy, f"documents/{entry['ordinal']:06d}/chapters/{entry['chapter']}")
    reports = [path for path in (parent / 'report.json', chapter / 'report.json') if path.exists()]
    return any(_load_json(path).get('success') is True or
               any(row.get('id') == entry['chapter'] and row.get('success') is True
                   for row in _load_json(path).get('chapters', [])) for path in reports)


def _legacy_product(legacy, entry, document, configuration):
    """Re-derive the fixed legacy location and validate its original producer/source."""
    key = f"{entry['ordinal']:06d}"
    child = _inside(legacy, f'sources/{key}.tei.xml')
    directory = _inside(legacy, f"documents/{key}/chapters/{entry['chapter']}")
    parent = _inside(legacy, f'documents/{key}')
    corpus_report = _load_json(legacy / 'report.json')
    if (corpus_report.get('profile') != 'tei-corpus-import-v1'
            or corpus_report.get('source', {}).get('sha256') != configuration['source_sha256']):
        raise ValueError('Legacy corpus source binding mismatch')
    producer = corpus_report['options']
    for name in ('model', 'reasoning', 'target_tokens', 'request_max_chars'):
        if producer.get(name) != configuration[name]:
            raise ValueError('Legacy producer configuration mismatch: ' + name)
    if producer.get('model_config') != configuration['model_config']:
        raise ValueError('Legacy provider configuration mismatch')
    workflow = legacy.parent.parent / 'workflow.json'
    if legacy.parent.name == 'attempts' and workflow.exists():
        original = _load_json(workflow)['configuration']
        if original != {k: v for k, v in configuration.items() if k not in {'timeout', 'max_retries'}}:
            raise ValueError('Legacy workflow producer configuration mismatch')
    if _sha256(child) != entry['child_sha256']:
        raise ValueError('Legacy original child hash mismatch')
    original = read_tei(child)
    verify_source_snapshot(original)
    scopes = chapter_scopes(original, target_tokens=configuration['target_tokens'])
    manifest = _load_json(parent / 'manifest.json')
    expected = [{**scope, 'output': f"chapters/{scope['id']}"} for scope in scopes]
    if (manifest.get('source_sha256') != entry['child_sha256']
            or manifest.get('target_tokens') != configuration['target_tokens']
            or manifest.get('chapters') != expected):
        raise ValueError('Legacy chapter manifest source/scope mismatch')
    scope = next((scope for scope in scopes if scope['id'] == entry['chapter']), None)
    if scope is None:
        raise ValueError('Legacy chapter scope missing')
    expected_document = _section_document(original, scope)
    relocated = deepcopy(expected_document)
    relocated['source']['tei_path'] = document['source']['tei_path']
    if relocated != document:
        raise ValueError('Legacy original chapter differs from cached block')
    parent_report = _load_json(parent / 'report.json')
    rows = [row for row in parent_report['chapters'] if row['id'] == entry['chapter']]
    if (parent_report['source'] != original['source'] or len(rows) != 1
            or rows[0].get('success') is not True or rows[0].get('memory_published') is not True
            or rows[0].get('record_ids') != scope['record_ids']
            or rows[0].get('output') != f"chapters/{entry['chapter']}"):
        raise ValueError('Legacy chapter publication report mismatch')
    options_paths = [directory / 'options.json', *sorted(directory.glob('windows/*/options.json'))]
    for path in options_paths:
        producer = _load_json(path)
        if (producer.get('prompts') != configuration['prompts']
                or producer.get('schema_sha256') != configuration['base_schema_sha256']
                or producer.get('model_config') != configuration['model_config']
                or producer.get('model_requested') != configuration['model']
                or producer.get('reasoning') != configuration['reasoning']
                or producer.get('candidate_alias_policy') != configuration.get('candidate_alias_policy')
                or producer.get('request_max_chars') != configuration['request_max_chars']):
            raise ValueError('Legacy chapter producer prompt/model/schema mismatch')
    reconstruction = deepcopy(expected_document)
    approvals = directory / 'alias_reviews.json'
    if approvals.exists():
        reconstruction['_reviewed_aliases'] = _load_json(approvals)
    if 'alias_decision_policy' in _load_json(directory/'options.json'):
        reviewed = load_publication_payload(directory,document=reconstruction)
        if _proposal(reviewed) != _load_json(directory/'proposal.json'):
            raise ValueError('Legacy product differs from its explicit alias publication projection')
    rebuilt = materialize(_load_json(directory / 'proposal.json'), reconstruction,
                          narrative_profile=PRIMARY_SOURCE_PROFILE)
    if json.loads(_encoded(rebuilt)) != _load_json(directory / 'product.json'):
        raise ValueError('Legacy product differs from original source-bound proposal')
    _verify_product(directory, expected_document)
    _verify_product(directory, document, relocated=True)
    return directory



# Only literal, known candidate-validation messages may become warnings.
_REJECTIONS = {
    'Alias must be literal in cited source': 'alias_source_rejected',
    'Task fields must not be blank': 'blank_candidate_field',
    'Invalid episode boundaries': 'episode_boundaries_rejected',
    'Duplicate aliases': 'duplicate_aliases',
    'Episodes must cover every source record exactly once in order': 'source_coverage_rejected',
}


def _diagnostic(directory):
    paths = [directory / 'report.json', *sorted(directory.glob('windows/*/report.json'))]
    for path in paths:
        if not path.exists():
            continue
        report = _load_json(path)
        code = _REJECTIONS.get(report.get('reason'))
        if (report.get('profile') == 'single-source-review-v1'
                and report.get('success') is False and report.get('memory_published') is False
                and report.get('phase') == 'review' and report.get('error_type') == 'ValueError'
                and code):
            validation = path.parent / 'review/validation.json'
            if validation.exists():
                check = _load_json(validation)
                if (check.get('passed') is not False or check.get('error_type') != 'ValueError'
                        or check.get('reason') != report['reason']):
                    continue
            return {'code': code, 'stage': 'review'}
    return None


def _recover_product(directory, document, configuration):
    """Recheck producer, reviewed payload and persistence without any model execution."""
    _verify_product(directory, document)
    if producer_policy(directory)!=configuration.get('alias_decision_policy',LEGACY_POLICY):
        raise ValueError('Published producer configuration mismatch: alias publication policy')
    if candidate_alias_policy(directory)!=configuration.get('candidate_alias_policy'):
        raise ValueError('Published producer configuration mismatch: candidate alias policy')
    reconstruction = deepcopy(document)
    approvals = directory / 'alias_reviews.json'
    if approvals.exists():
        reconstruction['_reviewed_aliases'] = _load_json(approvals)
    windowed = (directory / 'window_plan.json').exists()
    paths = sorted(directory.glob('windows/*/options.json')) if windowed else [directory / 'options.json']
    if not paths:
        raise ValueError('Missing publication producer options')
    for path in paths:
        producer = _load_json(path)
        if (producer.get('prompts') != configuration['prompts']
                or producer.get('schema_sha256') != configuration['base_schema_sha256']
                or producer.get('model_config') != configuration['model_config']
                or producer.get('model_requested') != configuration['model']
                or producer.get('reasoning') != configuration['reasoning']
                or producer.get('alias_decision_policy',LEGACY_POLICY) != configuration.get('alias_decision_policy',LEGACY_POLICY)
                or producer.get('candidate_alias_policy') != configuration.get('candidate_alias_policy')
                or producer.get('source_sha256') != document['source']['tei_sha256']
                or producer.get('request_max_chars') != configuration['request_max_chars']):
            raise ValueError('Published producer configuration mismatch')
        if _load_json(path.parent / 'review/validation.json') != {'passed': True}:
            raise ValueError('Publication review validation missing')
    payload = load_publication_payload(directory,document=reconstruction)
    validate_payload(payload, reconstruction)
    proposal = _proposal(payload)
    if proposal != _load_json(directory / 'proposal.json'):
        raise ValueError('Published proposal differs from reviewed candidate')
    rebuilt = materialize(proposal, reconstruction, narrative_profile=PRIMARY_SOURCE_PROFILE)
    product = _load_json(directory / 'product.json')
    rebuilt['memory'] = _canonical_memory(rebuilt['memory'])
    product['memory'] = _canonical_memory(product['memory'])
    if json.loads(_encoded(rebuilt)) != product:
        raise ValueError('Published product differs from reviewed candidate')


def _block_ids(value, name):
    if value is None:
        return set()
    if (not isinstance(value, list) or any(not isinstance(item, str) for item in value)
            or len(set(value)) != len(value)):
        raise ValueError(name + ' must be a list of distinct block IDs')
    return set(value)


def run_cached_import(source, cache_root, output, workers=32, model_config=None, *,
                      stop_event=None, legacy_attempt=None, skip_blocks=None,
                      advance_merge=False, **options):
    """Continue independent blocks; retry unresolved blocks only on a new invocation.

    skip_blocks is a persistent exclusion list, outside the producer fingerprint.
    advance_merge records an unimplemented handoff, never a completed merge.
    """
    skips = _block_ids(skip_blocks, 'skip_blocks')
    if type(advance_merge) is not bool:
        raise ValueError('Conflicting block controls or invalid advance_merge')
    if type(workers) is not int or not 1 <= workers <= 64:
        raise ValueError('workers must be an integer from 1 to 64')
    if options.keys() - _OPTIONS:
        raise ValueError('Unsupported cached import options')
    source, root, output = Path(source).resolve(), Path(cache_root).resolve(), Path(output).resolve()
    if source.is_relative_to(output) or output.is_relative_to(root) or root.is_relative_to(output):
        raise ValueError('Source/cache must be outside execution output')
    stop = stop_event if stop_event is not None else threading.Event()
    effective = {'model': 'gpt-6.1-sol', 'reasoning': 'high', 'max_retries': 2,
                 'request_max_chars': 262144, 'target_tokens': 8000, **options,
                 'model_config': model_config}
    with _lock(output, '.import.lock'), _signals(stop):
        configuration, _ = _configuration(source, effective)
        # Include public operational options as well; executable location is not a producer identity.
        configuration['max_retries'] = effective['max_retries']
        configuration['timeout'] = effective.get('timeout', 600)
        fingerprint = hashlib.sha256(_encoded(configuration)).hexdigest()
        path = output / 'state.json'
        if path.exists():
            state = _load_json(path)
            if (state.get('profile') != PROFILE or state.get('fingerprint') != fingerprint
                    or state.get('configuration') != configuration or state.get('cache_root') != str(root)):
                raise ValueError('Block execution configuration fingerprint mismatch')
        else:
            state = {'profile': PROFILE, 'fingerprint': fingerprint, 'configuration': configuration,
                     'cache_root': str(root), 'status': 'planning', 'success': False, 'blocks': {}}
        supplied_legacy = Path(legacy_attempt).resolve() if legacy_attempt is not None else None
        if supplied_legacy is not None:
            if state.get('legacy_root') not in (None, str(supplied_legacy)):
                raise ValueError('Legacy root cannot change')
            if (supplied_legacy.is_relative_to(output) or supplied_legacy.is_relative_to(root)
                    or output.is_relative_to(supplied_legacy) or root.is_relative_to(supplied_legacy)):
                raise ValueError('Legacy root must be outside cache/execution output')
            state['legacy_root'] = str(supplied_legacy)
        legacy = Path(state['legacy_root']) if state.get('legacy_root') else None
        if legacy is not None:
            legacy_report = _load_json(legacy / 'report.json')
            if (legacy_report.get('profile') != 'tei-corpus-import-v1'
                    or legacy_report.get('source', {}).get('sha256') != configuration['source_sha256']):
                raise ValueError('Legacy corpus source binding mismatch')
        state.update(status='planning', success=False)
        _write_json(path, state)
        manifest = prepare_cache(source, root, effective['target_tokens'],
                                 effective['request_max_chars'], stop_event=stop)
        if manifest['status'] != 'completed':
            state.update(status='interrupted', total=None, completed=0, warnings=0, failed=0, skipped=0, pending=None)
            _write_json(path, state)
            return state
        entries = manifest['blocks']
        ids = {entry['id'] for entry in entries}
        if state['blocks'].keys() - ids:
            raise ValueError('Execution state contains unknown cached blocks')
        if skips - ids:
            raise ValueError('Unknown skip block ID')
        counts = {'completed': 0, 'warnings': 0, 'failed': 0, 'skipped': 0}
        state.update(total=manifest['total'], status='running')

        def save():
            state.update(counts, pending=manifest['total'] - sum(counts.values()))
            _write_json(path, state)
            event('block.progress', phase=state['status'], total=manifest['total'],
                  **counts, warning=counts['warnings'], in_flight=len(pending))

        def execute(entry, directory):
            started = time.monotonic()
            with context(block=entry['id'], output=directory):
                event('block.started')
                execution_stage = 'source'
                try:
                    try:
                        document = _block(root, entry)
                    except Exception as error:
                        raise _CacheIntegrityError('Cached source integrity failure') from error
                    if _empty_source(document):
                        return None
                    execution_stage = 'pipeline'
                    result = run_section(document, directory, **effective)
                    if result.get('success') is not True:
                        raise ValueError('Block extraction failed')
                    execution_stage = 'product_verification'
                    event('block.product.verify.start')
                    _verify_product(directory, document)
                    event('block.product.verify.done')
                    return _files(directory)
                except Exception as error:
                    diagnostic = _diagnostic(directory) or {
                        'code': {'Published product and persisted memory differ': 'product_persistence_mismatch',
                                 'Published SQLite differs from persisted memory': 'sqlite_export_mismatch',
                                 'Published SQLite integrity check failed': 'sqlite_integrity_failed',
                                 'Published source snapshot differs from cached block': 'source_snapshot_mismatch'
                                 }.get(str(error), 'block_execution_error'),
                        'stage': execution_stage}
                    frames = [{'file': Path(frame.filename).name, 'function': frame.name, 'line': frame.lineno}
                              for frame in traceback.extract_tb(error.__traceback__)]
                    _write_json(directory.parent / (directory.name + '.diagnostic.json'),
                                {**diagnostic, 'error_type': type(error).__name__, 'frames': frames})
                    event('block.rejected' if _diagnostic(directory) else 'block.failed',
                          level=logging.WARNING if _diagnostic(directory) else logging.ERROR,
                          **diagnostic, error_type=type(error).__name__, location=frames[-1] if frames else None)
                    raise
                finally:
                    event('block.elapsed', elapsed_seconds=round(time.monotonic() - started, 2))

        pending = {}
        # Validate every reusable result before scheduling any new paid work.
        todo = []
        for checked, entry in enumerate(entries, 1):
            if checked == 1 or checked % 25 == 0:
                event('block.verify', checked=checked, total=len(entries), reused=counts['skipped'])
            receipt = state['blocks'].get(entry['id'])
            document = _block(root, entry)
            if receipt and (receipt.get('fingerprint') != fingerprint
                            or receipt.get('block_sha256') != entry['sha256']):
                raise ValueError('Block receipt producer/source mismatch')
            if receipt and receipt['status'] not in {'completed', 'skipped', 'warning', 'failed', 'running', 'pending'}:
                raise ValueError('Unknown block receipt status')
            if receipt and receipt['status'] in {'failed', 'running', 'warning'} and receipt.get('output'):
                directory = _inside(output, receipt['output'])
                report_path = directory / 'report.json'
                if report_path.exists() and _load_json(report_path).get('success') is True:
                    _recover_product(directory, document, configuration)
                    receipt.update(status='completed', files=_files(directory))
                    event('block.recovered', block=entry['id'], output=directory, model_called=False)
                else:
                    diagnostic = _diagnostic(directory)
                    if diagnostic:
                        receipt.update(status='warning', diagnostic=diagnostic)
                    elif receipt['status'] == 'running':
                        receipt.update(status='pending')
            if entry['id'] in skips and receipt and receipt['status'] == 'completed':
                raise ValueError('Published blocks cannot be retried or manually skipped')
            if entry['id'] in skips:
                if receipt is None:
                    receipt = {'fingerprint': fingerprint, 'block_sha256': entry['sha256']}
                    state['blocks'][entry['id']] = receipt
                receipt.update(status='skipped', reason='manual_skip')
            if receipt and receipt['status'] in {'completed', 'skipped'}:
                if (receipt['fingerprint'] != fingerprint or receipt['block_sha256'] != entry['sha256']):
                    raise ValueError('Block receipt producer/source mismatch')
                if receipt['status'] == 'skipped':
                    if receipt.get('reason') != 'manual_skip' and (
                            receipt.get('reason') != 'empty_source' or not _empty_source(document)):
                        raise ValueError('Invalid empty source receipt')
                else:
                    if 'legacy_path' in receipt:
                        if legacy is None:
                            raise ValueError('Legacy receipt has no bound root')
                        directory = _legacy_product(legacy, entry, document, configuration)
                        if receipt['legacy_path'] != str(directory):
                            raise ValueError('Legacy receipt path differs from bound root')
                    else:
                        directory = _inside(output, receipt['output'])
                    if _files(directory) != receipt['files']:
                        raise ValueError('Block receipt product hash mismatch')
                    _verify_product(directory, document, relocated='legacy_path' in receipt)
                counts['skipped'] += 1
            elif legacy is not None and _legacy_success(legacy, entry):
                directory = _legacy_product(legacy, entry, document, configuration)
                state['blocks'][entry['id']] = {
                    'status': 'completed', 'legacy_path': str(directory),
                    'fingerprint': fingerprint, 'block_sha256': entry['sha256'],
                    'files': _files(directory)}
                counts['skipped'] += 1
            else:
                event('block.resume.pending', block=entry['id'], previous_status=receipt.get('status') if receipt else 'new')
                todo.append(entry)
        save()
        iterator = iter(todo)
        exhausted = False
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix='tei-block') as pool:
            while True:
                while not stop.is_set() and not exhausted and len(pending) < workers:
                    entry = next(iterator, None)
                    if entry is None:
                        exhausted = True
                        break
                    base = output / 'blocks' / entry['id'] / 'attempts'
                    base.mkdir(parents=True, mode=0o700, exist_ok=True)
                    ordinal = 0
                    while (base / f'{ordinal:06d}').exists():
                        ordinal += 1
                    directory = base / f'{ordinal:06d}'
                    receipt = {'status': 'running', 'output': str(directory.relative_to(output)),
                               'fingerprint': fingerprint, 'block_sha256': entry['sha256']}
                    state['blocks'][entry['id']] = receipt
                    pending[pool.submit(copy_context().run, execute, entry, directory)] = (entry, receipt)
                    save()
                if not pending:
                    break
                done, _ = wait(pending, timeout=0.2, return_when=FIRST_COMPLETED)
                for future in done:
                    entry, receipt = pending.pop(future)
                    try:
                        files = future.result()
                        if files is None:
                            receipt.pop('output')
                            receipt.update(status='skipped', reason='empty_source')
                            counts['skipped'] += 1
                        else:
                            receipt.update(files=files, status='completed')
                            counts['completed'] += 1
                    except _CacheIntegrityError:
                        state.update(status='failed', success=False)
                        save()
                        raise
                    except Exception as error:
                        # Transport exceptions may include account details; persist only their type.
                        receipt.update(status='failed', error_type=type(error).__name__)
                        counts['failed'] += 1
                        try:
                            diagnostic = _diagnostic(_inside(output, receipt['output']))
                        except (ValueError, OSError, TypeError, KeyError):
                            diagnostic = None
                        if type(error) is ValueError and diagnostic:
                            receipt.update(status='warning', diagnostic=diagnostic)
                            counts['failed'] -= 1
                            counts['warnings'] += 1
                        else:
                            receipt['diagnostic'] = {'code': 'block_execution_error', 'stage': 'execution'}
                    event('block.result', block=entry['id'], status=receipt['status'],
                          output=receipt.get('output'), code=receipt.get('diagnostic', {}).get('code'))
                    save()
        if _sha256(source) != manifest['source_sha256']:
            state.update(status='failed', success=False, error_type='SourceChanged')
            save()
            raise ValueError('Source changed during cached import')
        success = counts['completed'] + counts['skipped'] == manifest['total']
        state.update(current_stage='extraction', notImplemented=False,
                     success=success and not stop.is_set(),
                     status='interrupted' if stop.is_set() else
                     'completed_with_errors' if counts['failed'] else
                     'completed_with_warnings' if counts['warnings'] else 'completed')
        if (advance_merge or state.get('stages', {}).get('concept_merge') == 'not_implemented') and (
                success and not pending and not stop.is_set()):
            state.update(current_stage='concept_merge', status='awaiting_concept_merge',
                         success=False, notImplemented=True,
                         stages={'extraction': 'completed', 'concept_merge': 'not_implemented'})
        save()
        return state
