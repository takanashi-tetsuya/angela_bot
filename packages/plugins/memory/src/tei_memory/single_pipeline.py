"""Full extraction/review with one bounded alias-source rewrite when necessary."""
from __future__ import annotations

from .model_config import public_config

from copy import deepcopy
import hashlib
import json
import logging
from pathlib import Path

from packages.plugins.memory.src.sennmem.store import MemoryStore
from .log import event, source_event
from .prompt_config import load_prompts
from .alias_review import adjudicate
from .alias_publication import (POLICY as ALIAS_DECISION_POLICY, CANDIDATE_ALIAS_POLICY,
                                canonicalize_candidate_aliases, prepare_publication_payload)
from .proposal_ops import alias_match
from .codex_cli import _validate
from .single_transport import validate_model
from .model_config import run_stage, validate_config
from .extraction import ROOT, _write, materialize
from .primary_source import PRIMARY_SOURCE_PROFILE, evidence_schema, selected_languages, source_text
from .natural_source import verify_source_snapshot
from .task_contracts import task_schema, validate_task

PROFILE = 'single-source-review-v1'
PROMPTS = {key: value for key, value in load_prompts().items() if key != 'alias_review'}
LIMITATIONS = {'semantic_truth_guaranteed': False, 'completeness_evaluated': False,
               'review_is_semantic_truth_certificate': False,
               'acceptance': 'structural/source binding and persistence verified; model prose remains unverified'}


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _object(properties):
    return dict(type='object', properties=properties, required=list(properties), additionalProperties=False)


def full_schema(document):
    """Bind source locators now; endpoints are validated after the full reply."""
    properties = {collection: task_schema(task, document, narrative_profile=PRIMARY_SOURCE_PROFILE)['properties'][collection]
                  for task, collection in [('episode', 'episodes'), ('concept', 'concepts')]}
    properties['associations'] = dict(type='array', items=_object({
        'episode_id': dict(type='string', minLength=1),
        'concept_id': dict(type='string', minLength=1),
        'evidence': evidence_schema(document)}))
    return _object(properties)


def validate_payload(payload, document, *, check_alias_evidence=True):
    """Validate a complete payload; publication alias projections are separate."""
    schema = full_schema(document)
    _validate(payload, schema, schema)
    for task, collection in [('episode', 'episodes'), ('concept', 'concepts'),
                             ('association', 'associations')]:
        validate_task(task, {collection: payload[collection]}, document, payload=payload,
                      check_alias_evidence=check_alias_evidence, narrative_profile=PRIMARY_SOURCE_PROFILE)


def _proposal(payload):
    stages = deepcopy(payload['episodes'])
    for stage in stages:
        stage['links'] = [{'concept_id': row['concept_id'], 'evidence': deepcopy(row['evidence'])}
                          for row in payload['associations'] if row['episode_id'] == stage['id']]
    return {'stages': stages, 'concepts': deepcopy(payload['concepts']),
            '_association_profile': 'explicit-source-v1'}


def _canonical(memory):
    return {key: sorted(value, key=lambda row: row['id']) if isinstance(value, list) else value
            for key, value in memory.items()}


def publish_payload(payload, document, output):
    """Publish only a fully validated source-bound payload."""
    output = Path(output)
    validate_payload(payload, document)
    source_path = Path(document['source']['tei_path'])
    source_hash = document['source']['tei_sha256']
    proposal = _proposal(payload)
    product = materialize(proposal, document, narrative_profile=PRIMARY_SOURCE_PROFILE)
    with MemoryStore(':memory:') as check:
        check.import_document(product['memory'])
    staging = output / 'memory.pending.sqlite'
    with MemoryStore(staging) as store:
        store.import_document(product['memory'])
    with MemoryStore(staging) as store:
        persisted = store.export_document()
    if _canonical(persisted) != _canonical(product['memory']):
        raise ValueError('Persisted memory differs from reviewed product')
    verify_source_snapshot(document)
    if _sha(source_path) != source_hash:
        raise ValueError('Source changed during publication')
    _write(output / 'proposal.json', proposal)
    _write(output / 'persisted_memory.json', persisted)
    for name in ('inventory', 'citations'):
        _write(output / f'{name}.json', product[name])
    _write(output / 'product.json', product)
    staging.rename(output / 'memory.sqlite')


def run_single(document, output, *, codex_path='codex',
               reasoning='high', timeout=600, request_max_chars=262144, model='gpt-6-luna', publish=True, max_retries=2, model_config=None):
    """Run extraction/review plus at most one alias-source rewrite.

    Errors are re-raised after writing report.json. Raw transport artifacts remain
    under extraction/model and review/model, including malformed JSON replies.
    """
    if model_config is None:
        validate_model(model)
    else:
        model_config = validate_config(model_config)
    output = Path(output).resolve()
    if output.exists():
        raise ValueError('Single pipeline requires a fresh output directory')
    source_path = Path(document['source']['tei_path']).resolve()
    if source_path.is_relative_to(output):
        raise ValueError('Source must be outside output')
    if type(request_max_chars) is not int or request_max_chars < 1024:
        raise ValueError('request_max_chars must be an integer >=1024')
    # Alias adjudication annotates its working document, not the caller's source snapshot.
    document = deepcopy(document)
    output.mkdir(parents=True, exist_ok=False)
    completed = 0
    phase = 'setup'
    try:
        languages = selected_languages(document)
        verify_source_snapshot(document)
        source_hash = _sha(source_path)
        if source_hash != document['source']['tei_sha256']:
            raise ValueError('Source hash differs from supplied document')
        source = source_text(document)
        options = {'profile': PROFILE, 'source_sha256': source_hash,
                   'alias_decision_policy': ALIAS_DECISION_POLICY,
                   'candidate_alias_policy': CANDIDATE_ALIAS_POLICY,
                   'source': deepcopy(document['source']), 'source_language': 'per-record', 'record_languages': languages,
                   'narrative_profile': PRIMARY_SOURCE_PROFILE,
                   'codex_path': str(codex_path), 'model_requested': model,
                   'reasoning': reasoning, 'timeout': timeout,
                   'request_max_chars': request_max_chars, 'semantic_tasks': 2,
                   'task_order': ['extraction', 'review'], 'max_retries': max_retries,
                   'alias_evidence_validation': 'review and publication; raw replies preserved, exact duplicate aliases collapsed for validation',
                   'alias_source_rewrite_limit': 1, 'structural_retries': 0, 'nli_enabled': False, 'completion_enabled': False,
                   'implementation': {str(path.relative_to(ROOT)): _sha(path)
                                      for package in ('tei_memory', 'sennmem')
                                      for path in sorted((ROOT / 'src' / package).glob('*.py'))},
                   'schema_sha256': _sha(ROOT / 'configs/tei_memory.schema_v6.json'),
                   'prompts': PROMPTS, 'model_config': public_config(model_config), 'limitations': LIMITATIONS}
        _write(output / 'options.json', options)
        _write(output / 'source.json', document['source'])
        _write(output / 'source_document.json', document)
        (output / 'input.source.txt').write_text(source)
        schema = full_schema(document)
        payload = None
        rejected_alias_count = 0
        for phase in ('extraction', 'review'):
            event('stage.start', phase=phase, output=output, model=model)
            source_event(source, phase=phase, output=output)
            directory = output / phase
            directory.mkdir()
            request = {'TASK': phase, 'SOURCE_TEXT': source}
            if phase == 'review':
                request['CANDIDATE'] = deepcopy(payload)
            _write(directory / 'schema.json', schema)
            _write(directory / 'request.json', request)
            (directory / 'instructions.txt').write_text(PROMPTS[phase])
            size = len(json.dumps({'instructions': PROMPTS[phase], 'data': request}, ensure_ascii=False))
            if size + 512 > request_max_chars:
                raise ValueError('Full request exceeds request_max_chars; source/candidate were not truncated')
            response = run_stage(stage=phase, model_config=model_config, workdir=directory / 'model', system_prompt=PROMPTS[phase],
                                      data=request, schema=schema, codex_path=codex_path, model=model,
                                      reasoning_effort=reasoning, timeout=timeout, max_retries=max_retries)
            completed += 1
            raw = response['output']
            _write(directory / 'candidate.json', raw)
            payload = canonicalize_candidate_aliases(raw)
            if phase == 'review':
                validate_payload(payload, document, check_alias_evidence=False)
                alias_errors = [{'concept_id': concept['id'], 'alias': alias,
                                 'evidence': deepcopy(concept['evidence'])}
                                for concept in payload['concepts'] for alias in concept['aliases']
                                if not alias_match(concept, alias, document)]
                if alias_errors:
                    rewrite = output / 'alias_rewrite'
                    rewrite.mkdir()
                    request = {'TASK': 'review', 'SOURCE_TEXT': source,
                               'CANDIDATE': deepcopy(payload), 'ALIAS_ERRORS': alias_errors}
                    instructions = (PROMPTS['review'] + '\nReturn a complete rewritten payload. The listed aliases '
                                    'have no match in their cited source fields. Verify them against the original '
                                    'source and correct the evidence or the unsupported alias. Preserve source '
                                    'bindings; do not invent evidence. This is the only rewrite round.')
                    _write(directory / 'initial_candidate.json', raw)
                    _write(rewrite / 'request.json', request)
                    _write(rewrite / 'schema.json', schema)
                    (rewrite / 'instructions.txt').write_text(instructions)
                    size = len(json.dumps({'instructions': instructions, 'data': request}, ensure_ascii=False))
                    if size + 512 > request_max_chars:
                        raise ValueError('Alias rewrite exceeds request_max_chars; source was not truncated')
                    response = run_stage(stage='review', model_config=model_config, workdir=rewrite / 'model',
                                         system_prompt=instructions, data=request, schema=schema,
                                         codex_path=codex_path, model=model, reasoning_effort=reasoning,
                                         timeout=timeout, max_retries=max_retries)
                    completed += 1
                    raw = response['output']
                    _write(rewrite / 'candidate.json', raw)
                    payload = canonicalize_candidate_aliases(raw)
                    validate_payload(payload, document, check_alias_evidence=False)
                    _write(directory / 'candidate.json', raw)
                if adjudicate(payload, document, output / 'alias_review',
                              request_max_chars=request_max_chars, model_config=model_config, codex_path=codex_path,
                              model=model, reasoning_effort=reasoning, timeout=timeout,
                              max_retries=max_retries):
                    completed += 1
                    _write(output / 'alias_reviews.json', document['_reviewed_aliases'])
                payload, rejected_alias_count = prepare_publication_payload(raw,document,output)
                if rejected_alias_count:
                    event('stage.warning',level=logging.WARNING,phase='alias_review',output=output,
                          code='reviewer_rejected_alias_excluded',count=rejected_alias_count)
            try:
                validate_payload(payload, document, check_alias_evidence=phase == 'review')
            except Exception as error:
                _write(directory / 'validation.json', {'passed': False, 'error_type': type(error).__name__,
                                                       'reason': str(error)})
                raise
            _write(directory / 'validation.json', {'passed': True})
            event('stage.validated', phase=phase, output=output)
        phase = 'publication'
        event('publication.start', output=output, publish=publish)
        verify_source_snapshot(document)
        if _sha(source_path) != source_hash:
            raise ValueError('Source changed before publication')
        if publish:
            publish_payload(payload, document, output)
        result = {'profile': PROFILE, 'status': 'source_reviewed', 'success': True,
                  'publishable': publish, 'memory_published': publish, 'semantic_tasks_completed': completed,
                  'alias_decision_policy': ALIAS_DECISION_POLICY,
                  'warnings': ([{'code':'reviewer_rejected_alias_excluded','count':rejected_alias_count}]
                               if rejected_alias_count else []),
                  'limitations': LIMITATIONS}
        _write(output / 'report.json', result)
        event('unit.done', output=output, published=publish)
        return result
    except Exception as error:
        _write(output / 'report.json', {'profile': PROFILE, 'status': 'failed', 'success': False,
               'publishable': False, 'memory_published': False, 'phase': phase,
               'semantic_tasks_completed': completed, 'error_type': type(error).__name__,
               'reason': str(error), 'limitations': LIMITATIONS})
        raise
