"""Persistent extraction attempts, followed by an explicitly unimplemented merge stage."""
from __future__ import annotations

from .model_config import public_config

import fcntl
import hashlib
import json
from pathlib import Path

from . import chapter_pipeline, single_pipeline
from .corpus_import import (
    _OPTIONS, _load_json, _resume_receipt, _sha256, _signature, _write_json, run_corpus,
)
from .extraction import ROOT
from .alias_review import PROMPT as ALIAS_REVIEW_PROMPT
from .alias_publication import POLICY as ALIAS_DECISION_POLICY, CANDIDATE_ALIAS_POLICY
from .log import event, operation

VERSION = 1
PROFILE = 'tei-import-workflow-v1'


def _configuration(source, options):
    signature = _signature(source)
    source_sha = _sha256(source)
    if _signature(source) != signature:
        raise ValueError('Source changed while computing workflow fingerprint')
    configuration = {
        'source_sha256': source_sha,
        'model_config': public_config(options.get('model_config')),
        'model': options.get('model', 'gpt-6.1-sol'),
        'reasoning': options.get('reasoning', 'high'),
        'target_tokens': options.get('target_tokens', 8000),
        'request_max_chars': options.get('request_max_chars', 262144),
        'prompts': single_pipeline.PROMPTS,
        'alias_review_prompt': ALIAS_REVIEW_PROMPT,
        'alias_decision_policy': ALIAS_DECISION_POLICY,
        'candidate_alias_policy': CANDIDATE_ALIAS_POLICY,
        'full_schema': single_pipeline.full_schema({'records': [
            {'index': 0, 'languages': {'ja': 'source schema binding'}},
        ]}),
        'base_schema_sha256': _sha256(ROOT / 'configs/tei_memory.schema_v6.json'),
        'implementation_profile': {
            'workflow': PROFILE, 'chapters': chapter_pipeline.PROFILE,
            'single': single_pipeline.PROFILE,
        },
    }
    encoded = json.dumps(configuration, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    return configuration, hashlib.sha256(encoded.encode('utf-8')).hexdigest()


def _successful_report(attempt, source_sha):
    report = _load_json(attempt / 'report.json')
    if (report.get('profile') != 'tei-corpus-import-v1'
            or report.get('source', {}).get('sha256') != source_sha
            or report.get('status') != 'completed' or report.get('success') is not True
            or report.get('failed') != 0 or report.get('errors') != []):
        raise ValueError('Extraction report is not a successful source-bound corpus report')
    counts = [report.get(key) for key in ('scanned', 'submitted', 'completed', 'skipped')]
    if (any(type(value) is not int or value < 0 for value in counts)
            or counts[0] == 0 or counts[0] != counts[2] + counts[3]
            or counts[1] != counts[2]):
        raise ValueError('Extraction report counts are inconsistent')
    for ordinal in range(report['scanned']):
        receipt = _load_json(attempt / 'receipts' / f'{ordinal:06d}.json')
        if _resume_receipt(attempt, ordinal, source_sha, receipt['child_sha256'],
                           receipt['document_xml_id']) is None:
            raise ValueError('Extraction report contains an incomplete receipt')
    return report


def _advance(state):
    state['stages']['extraction'] = 'completed'
    state['stages']['concept_merge'] = 'not_implemented'
    state['current_stage'] = 'concept_merge'
    state['status'] = 'awaiting_concept_merge'


def _result(state):
    return {**state, 'success': state['current_stage'] == 'completed',
            'notImplemented': state['current_stage'] == 'concept_merge'}


def run_import(source, output, workers=32, resume_from=None, **options):
    """Resume extraction without changing prior attempts or claiming merge completion.

    Transport settings, workers and the per-invocation document limit are not semantic
    configuration. Explicit migration resumes are accepted only at initialization;
    their producer compatibility must be checked by the caller.
    """
    if type(workers) is not int or not 1 <= workers <= 32:
        raise ValueError('workers must be an integer from 1 to 32')
    if options.keys() - _OPTIONS - {'limit'}:
        raise ValueError('Unsupported import options: ' + ', '.join(sorted(options.keys() - _OPTIONS - {'limit'})))
    limit = options.get('limit')
    if limit is not None and (type(limit) is not int or limit < 1):
        raise ValueError('limit must be a positive integer or None')
    source, output = Path(source).resolve(), Path(output).resolve()
    if source.is_relative_to(output):
        raise ValueError('Source must be outside workflow output')
    previous = Path(resume_from).resolve() if resume_from is not None else None
    if previous is not None and previous.name == 'report.json':
        previous = previous.parent
    if previous is not None and previous.is_relative_to(output):
        raise ValueError('Explicit resume source must be outside workflow output')
    output.mkdir(parents=True, mode=0o700, exist_ok=True)
    with (output / '.workflow.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError('Import workflow is locked by another process') from error
        with operation('workflow.fingerprint', source=source):
            configuration, fingerprint = _configuration(source, options)
        state_path = output / 'workflow.json'
        if state_path.exists():
            state = _load_json(state_path)
            if (state.get('version') != VERSION or state.get('profile') != PROFILE
                    or state.get('configuration_fingerprint') != fingerprint
                    or state.get('configuration') != configuration):
                raise ValueError('Workflow configuration fingerprint or version mismatch; refusing reset')
            if previous is not None and str(previous) != state.get('resume_from'):
                raise ValueError('Explicit resume_from cannot change an existing workflow')
        else:
            if (output / 'attempts').exists():
                raise ValueError('Workflow state missing but attempts already exist; refusing reset')
            state = {'version': VERSION, 'profile': PROFILE,
                     'configuration': configuration, 'configuration_fingerprint': fingerprint,
                     'source': str(source), 'output': str(output),
                     'current_stage': 'extraction', 'status': 'pending',
                     'stages': {'extraction': 'pending', 'concept_merge': 'pending'},
                     'attempts': [], 'latest_report': None,
                     'resume_from': str(previous) if previous is not None else None}
            _write_json(state_path, state)
        stage = state['current_stage']
        event('workflow.stage', current_stage=stage, status=state['status'], attempts=len(state['attempts']))
        if stage in {'concept_merge', 'completed'}:
            event('workflow.wait', current_stage=stage, status=state['status'])
            return _result(state)
        if stage != 'extraction':
            raise ValueError('Unknown workflow stage; refusing reset')
        # Recover the commit gap after corpus publication but before workflow advancement.
        if state['attempts']:
            last = output / state['attempts'][-1]['output']
            if (last / 'report.json').is_file():
                report = _load_json(last / 'report.json')
                if report.get('success') is True:
                    _successful_report(last, configuration['source_sha256'])
                    state['attempts'][-1]['status'] = 'completed'
                    _advance(state)
                    _write_json(state_path, state)
                    return _result(state)
        previous = Path(state['resume_from']) if state['resume_from'] else None
        for entry in reversed(state['attempts']):
            candidate = output / entry['output']
            if (candidate / 'report.json').is_file():
                previous = candidate
                break
        ordinal = len(state['attempts'])
        relative = f'attempts/{ordinal:06d}'
        attempt = output / relative
        if attempt.exists():
            raise ValueError('Untracked extraction attempt exists; refusing overwrite')
        entry = {'output': relative, 'status': 'running',
                 'resume_from': str(previous) if previous is not None else None}
        event('workflow.attempt', current_stage='extraction', attempt=ordinal, resume_from=previous, output=attempt)
        state['attempts'].append(entry)
        state['latest_report'] = str(attempt / 'report.json')
        state['stages']['extraction'] = state['status'] = 'running'
        _write_json(state_path, state)
        try:
            run_corpus(source, attempt, workers=workers, resume_from=previous, **options)
            _successful_report(attempt, configuration['source_sha256'])
        except BaseException as error:
            entry.update(status='failed', error_type=type(error).__name__, reason=str(error))
            state['stages']['extraction'] = state['status'] = 'failed'
            _write_json(state_path, state)
            raise
        entry['status'] = 'completed'
        _advance(state)
        event('workflow.stage', current_stage=state['current_stage'], status=state['status'])
        _write_json(state_path, state)
        return _result(state)
