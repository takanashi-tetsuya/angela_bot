"""Independent, source-bound chapter extraction without a combined memory."""
from __future__ import annotations

from .model_config import public_config

from copy import deepcopy
import json
from pathlib import Path

from .log import event
from .extraction import _write
from .natural_source import verify_source_snapshot
from .single_pipeline import LIMITATIONS, PROMPTS, run_single, publish_payload
from .alias_publication import (POLICY as ALIAS_DECISION_POLICY, CANDIDATE_ALIAS_POLICY,
                                load_publication_payload, prepare_section_audit)
from .primary_source import source_text, token_text

PROFILE = 'independent-chapters-v1'


def chapter_scopes(document, target_tokens=8000):
    """Re-derive the default automatic structural partition from original XML."""
    from .section_plan import select_scopes

    return select_scopes(document, target_tokens=target_tokens)


def _section_document(document, scope):
    selected = {key: deepcopy(value) for key, value in document.items()
                if key not in {'records', 'record_order', 'record_by_id', 'record_by_index'}}
    selected['records'] = [deepcopy(document['record_by_id'][identifier])
                           for identifier in scope['record_ids']]
    selected['record_order'] = list(scope['record_ids'])
    selected['record_by_id'] = {row['id']: row for row in selected['records']}
    selected['record_by_index'] = {str(row['index']): row for row in selected['records']}
    selected['chapter_scope'] = deepcopy(scope)
    return selected


def _source_tokens(document):
    import tiktoken

    return len(tiktoken.get_encoding('o200k_base').encode_ordinary(token_text(document)))


def section_windows(document, *, target_tokens, request_max_chars):
    """Plan contiguous record windows before any model call, without truncation."""
    windows, current = [], []
    for identifier in document['record_order']:
        proposed = current + [identifier]
        part = _window_document(document, proposed)
        text = source_text(part)
        tokens = _source_tokens(part)
        # Reserve space for review candidate growth; the actual request is checked again.
        fits = tokens <= target_tokens and len(text) * 3 + 8192 <= request_max_chars
        if not fits and current:
            windows.append(current)
            current = [identifier]
        else:
            current = proposed
        single_text = source_text(_window_document(document, current))
        if (_source_tokens(_window_document(document, current)) > target_tokens
                or len(single_text) * 3 + 8192 > request_max_chars):
            raise ValueError('One source record exceeds the window budget; no record was truncated')
    if current:
        windows.append(current)
    return windows


def _window_document(document, ids):
    result = _section_document(document, {'record_ids': ids})
    result['chapter_scope'] = deepcopy(document['chapter_scope'])
    result['window_scope'] = {'record_ids': list(ids)}
    return result


def run_section(document, output, *, target_tokens=8000, **options):
    text = source_text(document)
    limit = options.get('request_max_chars', 262144)
    tokens = _source_tokens(document)
    if tokens <= target_tokens and len(text) * 3 + 8192 <= limit:
        return run_single(document, output, **options)
    windows = section_windows(document, target_tokens=target_tokens, request_max_chars=limit)
    output = Path(output)
    output.mkdir(parents=True, exist_ok=False)
    combined = {'episodes': [], 'concepts': [], 'associations': []}
    report = {'profile': 'section-record-stream-v1', 'status': 'running', 'success': False,
              'memory_published': False, 'publishable': False, 'windows': [],
              'identity_policy': 'window-local; no speculative identity merge',
              'limitations': LIMITATIONS}
    _write(output / 'source_document.json', document)
    _write(output / 'window_plan.json', {'target_tokens': target_tokens,
                                       'tokenizer': 'o200k_base', 'windows': windows})
    _write(output / 'options.json', {**{k: public_config(v) if k == 'model_config' else str(v) if isinstance(v, Path) else v for k, v in options.items()}, 'prompts': PROMPTS,
                                   'alias_decision_policy': ALIAS_DECISION_POLICY,
                                   'candidate_alias_policy': CANDIDATE_ALIAS_POLICY,
                                   'target_tokens': target_tokens, 'max_retries': options.get('max_retries', 2)})
    try:
        document = deepcopy(document)
        document['_reviewed_aliases'] = []
        rejected_alias_count = 0
        for ordinal, ids in enumerate(windows):
            event('window.start', output=output, window=ordinal, records=len(ids))
            directory = output / 'windows' / f'{ordinal:06d}'
            window_document = _window_document(document, ids)
            window_document.pop('_reviewed_aliases',None)
            result = run_single(window_document, directory, publish=False, **options)
            rejected_alias_count += sum(row['count'] for row in result.get('warnings',[])
                                        if row.get('code')=='reviewer_rejected_alias_excluded')
            payload = load_publication_payload(directory)
            prefix = f'w{ordinal:06d}:'
            approvals = directory / 'alias_reviews.json'
            if approvals.is_file():
                for approval in json.loads(approvals.read_text()):
                    approval['concept_id'] = prefix + approval['concept_id']
                    document['_reviewed_aliases'].append(approval)
            for episode in payload['episodes']:
                episode['id'] = prefix + episode['id']
            for concept in payload['concepts']:
                concept['id'] = prefix + concept['id']
            for link in payload['associations']:
                link['episode_id'] = prefix + link['episode_id']
                link['concept_id'] = prefix + link['concept_id']
            for collection in combined:
                combined[collection].extend(payload[collection])
            report['windows'].append({'ordinal': ordinal, 'record_ids': ids,
                                      'semantic_tasks_completed': result['semantic_tasks_completed']})
            _write(output / 'report.json', report)
        _write(output / 'alias_reviews.json', document['_reviewed_aliases'])
        _write(output / 'reviewed_payload.json', combined)
        prepare_section_audit(output)
        publish_payload(combined, document, output)
        report.update(status='source_reviewed', success=True, memory_published=True,
                      alias_decision_policy=ALIAS_DECISION_POLICY,
                      warnings=[{'code':'reviewer_rejected_alias_excluded',
                                 'count':rejected_alias_count}] if rejected_alias_count else [],
                      publishable=True, semantic_tasks_completed=sum(row['semantic_tasks_completed'] for row in report['windows']))
        _write(output / 'report.json', report)
        return report
    except Exception as error:
        report.update(status='failed', error_type=type(error).__name__, reason=str(error))
        _write(output / 'report.json', report)
        raise


def run_chapters(document, output, *, target_tokens=8000, **run_single_kwargs):
    """Auto-select structural scopes and process them, windowing oversized scopes.

    Completed chapter products remain independently published on later failure;
    the parent never publishes a global memory or merges chapter identities.
    """
    output = Path(output).resolve()
    if output.exists():
        raise ValueError('Chapter pipeline requires a fresh output directory')
    if Path(document['source']['tei_path']).resolve().is_relative_to(output):
        raise ValueError('Source must be outside output')
    output.mkdir(parents=True, exist_ok=False)
    entries = []
    phase = 'setup'
    current = None
    report = {'profile': PROFILE, 'success': False, 'status': 'running',
              'publishable': False, 'memory_published': False,
              'source': deepcopy(document['source']), 'chapters': entries,
              'limitations': LIMITATIONS}
    options = {'model': 'gpt-6.1-sol', 'reasoning': 'high', **run_single_kwargs}
    try:
        if 'chapter_scope' in document:
            raise ValueError('run_chapters requires the full original document')
        verify_source_snapshot(document)
        from .section_plan import select_scopes

        scopes = select_scopes(document, target_tokens=target_tokens)
        manifest = {'profile': PROFILE, 'source': deepcopy(document['source']),
                    'source_sha256': document['source']['tei_sha256'],
                    'record_ids': list(document['record_order']),
                    'target_tokens': target_tokens, 'tokenizer': 'o200k_base',
                    'chapters': [{**scope, 'output': f"chapters/{scope['id']}"} for scope in scopes]}
        _write(output / 'manifest.json', manifest)
        event('section.plan', output=output, units=len(scopes), target_tokens=target_tokens)
        for scope in scopes:
            phase, current = 'chapter', scope['id']
            verify_source_snapshot(document)
            entry = {'id': current, 'output': f'chapters/{current}',
                     'record_ids': list(scope['record_ids']), 'status': 'running'}
            entries.append(entry)
            _write(output / 'report.json', report)
            event('section.start', output=output, unit=current, tokens=scope['token_count'], records=len(scope['record_ids']))
            result = run_section(_section_document(document, scope), output / entry['output'],
                                 target_tokens=target_tokens, **options)
            entry.update(status=result['status'], success=result['success'],
                         memory_published=result['memory_published'])
            if not result['success']:
                raise ValueError('Chapter extraction did not succeed')
            verify_source_snapshot(document)
            _write(output / 'report.json', report)
        phase = 'final_verification'
        verify_source_snapshot(document)
        report.update(success=True, status='chapters_source_reviewed')
        _write(output / 'report.json', report)
        return report
    except Exception as error:
        if entries and entries[-1]['status'] == 'running':
            entries[-1].update(status='failed', success=False, memory_published=False)
        report.update(status='failed', success=False, phase=phase, failed_chapter=current,
                      error_type=type(error).__name__, reason=str(error))
        _write(output / 'report.json', report)
        raise
