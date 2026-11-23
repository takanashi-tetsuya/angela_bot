"""A single bounded, resumable P6 batch over a verified L1 export and L2 release.

No automatic whole-graph iteration, activation, source edit or semantic retry.
Each dispatched step is durably journaled before transport; only completed exact
responses can be reused. Failed or interrupted dispatches require an explicit
external recovery decision and are never called again by this entry point.
"""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
import fcntl
import json
import os
from pathlib import Path
import tempfile

from .answer_growth import canonical, digest
from . import l1_canonicalize as p6
from .l1_driver import (EXPORT_CONTRACT as DRIVER_EXPORT_CONTRACT, LEGACY_EXPORT_CONTRACT,
                        StageModel, _report_summary)
from .l1_quality import GROUNDING_EXPORT_CONTRACT, audit
from .l1_seed import _ReleaseTargets
from .l1_windows import (ReleaseRecords, _json, file_sha256, read_artifact, verified_release,
                         write_artifact)
from .maintenance import _navigation

CONTRACT = 'sennmem-l1-finalize-run-v1'
EXPORT_CONTRACT = 'sennmem-l1-finalize-export-v1'
STAGES = {'propose': 'l1_batch_propose', 'review': 'l1_batch_review'}


def _read(path):
    from packages.plugins.memory.src.tei_memory.codex_cli import _strict_json
    return _strict_json(Path(path).read_text(encoding='utf-8'))


def _artifact_json(value):
    """Stable bytes across live dicts and the journal's sorted-key JSON replay."""
    return (canonical(value) + '\n').encode('utf-8')


def _inventory(records):
    return [{'target_kind': table[:-1], 'target_id': key, 'record_sha256': value}
            for table, hashes in records.hashes.items() for key, value in hashes.items()]


def _validate_source_units(records, grounding):
    fields = {'episode': ('summary',), 'concept': ('name', 'description'),
              'association': ('relation', 'status', 'weight', 'confidence')}
    for window in grounding.get('windows', []):
        for unit in window['grounding'].get('source_units', []):
            kind, identifier, field = unit.get('record_kind'), unit.get('record_id'), unit.get('field')
            if kind not in fields or field not in fields[kind]:
                raise ValueError('Grounding source unit names an unsupported semantic field')
            row = records.rows[kind + 's'].get(identifier)
            if row is None or unit.get('record_sha256') != digest(row):
                raise ValueError('Grounding source unit differs from its actual trusted L2 record')
            value = row[field] if isinstance(row[field], str) else str(row[field])
            if unit.get('value') != value:
                raise ValueError('Grounding source field value differs from the actual trusted L2 record')


def load_inputs(export_directory, release):
    """Verify all artifact bytes, native L2 targets and the entire source inventory."""
    contract = _read(Path(export_directory) / 'manifest.json').get('contract')
    if contract not in (DRIVER_EXPORT_CONTRACT, LEGACY_EXPORT_CONTRACT, EXPORT_CONTRACT):
        raise ValueError('P6 requires a verified P5 or P6 L1 export')
    export_directory = read_artifact(export_directory, contract)
    release, binding = verified_release(release)
    records = ReleaseRecords(release)
    document = _read(export_directory / 'document.json')
    _navigation(document, _ReleaseTargets(release))
    metadata = _read(export_directory / ('finalization.json' if contract == EXPORT_CONTRACT else 'driver.json'))
    if (metadata.get('document_sha256') != digest(document)
            or metadata.get('binding', {}).get('release_manifest_sha256') != binding['manifest_sha256']):
        raise ValueError('L1 export does not bind this document and L2 release')
    if (export_directory / 'grounding.json').exists():
        grounding_bytes = (export_directory / 'grounding.json').read_bytes()
        grounding = _read(export_directory / 'grounding.json')
        if grounding.get('source_version') != binding['manifest_sha256']:
            raise ValueError('Grounding belongs to a different source version')
        expected = _inventory(records)
        if sorted(grounding.get('source_inventory', []), key=canonical) != sorted(expected, key=canonical):
            raise ValueError('Grounding source inventory differs from the trusted L2 release')
    elif contract == LEGACY_EXPORT_CONTRACT:
        # Historical exports stay immutable. Their lack of source-side review is
        # explicit; native membership is still validated against the real release.
        grounding = {'contract': GROUNDING_EXPORT_CONTRACT, 'source_version': binding['manifest_sha256'],
                     'document_sha256': digest(document), 'source_inventory': _inventory(records),
                     'windows': [], 'seed_legacy_links': [row['id'] for table in ('hardlinks', 'exploration_edges')
                                                          for row in document[table]],
                     'origin': 'legacy_export_without_source_side_review'}
        grounding_bytes = _json(grounding)
    else:
        raise ValueError('Current L1 exports require their source-bound grounding ledger')
    _validate_source_units(records, grounding)
    audit(document, grounding)
    return {'export': export_directory, 'release': release, 'source_binding': binding, 'records': records,
            'document': document, 'grounding': grounding,
            'grounding_bytes': grounding_bytes,
            'input_manifest_sha256': file_sha256(export_directory / 'manifest.json')}


def remap_grounding(grounding, result):
    """Explicit native-ID projection; source IDs, quotes and wire refs are untouched.

    Original ledger bytes remain in grounding_original.json and the P6 audit.
    Collapsed equivalent-loop witnesses remain with retained=false and their
    original review verdict; they are also recorded in the projection report. A rejected historical witness does not
    assert membership in the resulting graph and is kept exactly as recorded.
    """
    value = deepcopy(grounding)
    remap, mappings = result['remap'], result['audit']['record_remap']
    changes, removed = [], []
    legacy = []
    for key in value.get('seed_legacy_links', []):
        possibilities = [mapping[key] for mapping in mappings.values() if key in mapping]
        if len(possibilities) != 1:
            raise ValueError('A legacy grounding ID must identify exactly one native link collection')
        target = possibilities[0]
        if target is not None and target not in legacy:
            legacy.append(target)
    value['seed_legacy_links'] = legacy
    for window in value.get('windows', []):
        kept = []
        for witness in window['grounding'].get('witnesses', []):
            original = deepcopy(witness)
            if witness.get('retained') is False:
                kept.append(witness)
                continue
            field = witness['field']
            if field == 'participant':
                witness['graph_id'] = remap.get(witness['graph_id'], witness['graph_id'])
                if 'existing_graph_id' in witness:
                    witness['existing_graph_id'] = remap.get(witness['existing_graph_id'],
                                                             witness['existing_graph_id'])
            else:
                table = 'hardlinks' if field in ('episodes', 'concepts') else 'exploration_edges'
                key = witness.get('existing_graph_id') or witness.get('graph_id')
                if key not in mappings[table]:
                    raise ValueError('A retained grounding witness names an absent original native link')
                target = mappings[table][key]
                if target is None:
                    removed.append({'window': window['window'], 'reason': 'collapsed_self_loop',
                                    'witness': original})
                    witness['retained'] = False
                    kept.append(witness)
                    continue
                # graph_id may originally be a deterministic equivalent of an
                # existing arbitrary ID. New graph_id always names the actual row.
                witness['graph_id'] = target
                if witness.get('existing_graph_id') is not None:
                    witness['existing_graph_id'] = target
            if 'node_id' in witness:
                witness['node_id'] = remap.get(witness['node_id'], witness['node_id'])
            if 'target_id' in witness and field not in ('episodes', 'concepts'):
                witness['target_id'] = remap.get(witness['target_id'], witness['target_id'])
            if witness != original:
                changes.append({'window': window['window'], 'before': original, 'after': deepcopy(witness)})
            kept.append(witness)
        window['grounding']['witnesses'] = kept
    value['document_sha256'] = digest(result['document'])
    value['canonicalization_projection'] = {'contract': p6.AUDIT_CONTRACT,
                                           'original_grounding_sha256': digest(grounding),
                                           'audit_sha256': result['audit']['audit_sha256']}
    return value, {'witness_rewrites': changes, 'removed_witnesses': removed,
                   'original_grounding_sha256': digest(grounding), 'grounding_sha256': digest(value)}


def _models(models):
    """Bind public model settings and disable transport retries in memory only."""
    from packages.plugins.memory.src.tei_memory.model_config import public_config

    if not isinstance(models, dict) or set(models) != set(STAGES):
        raise ValueError('P6 requires propose and review model adapters')
    actual, identities = {}, {}
    for name, stage in STAGES.items():
        model = models[name]
        if not isinstance(getattr(model, 'identity', None), dict) or not model.identity:
            raise ValueError('Each model adapter requires an explicit public identity')
        identity = deepcopy(model.identity)
        if isinstance(model, StageModel):
            if model.stage != stage:
                raise ValueError('P6 must use the existing propose and review stage routes')
            config = deepcopy(model.config)
            purpose = config['stages'][stage]['purpose']
            config['purposes'][purpose]['max_retries'] = 0
            model = StageModel(config, stage)
            public = public_config(config)
            provider = config['purposes'][purpose]['provider']
            identity['transport'] = {'purpose': public['purposes'][purpose],
                                     'stage': public['stages'][stage],
                                     'provider': next(row for row in public['provider'] if row['name'] == provider)}
        actual[name], identities[name] = model, identity
    return actual, identities


def _save(path, value):
    payload = deepcopy(value)
    payload['state_sha256'] = digest({key: item for key, item in payload.items() if key != 'state_sha256'})
    path = Path(path)
    fd, temporary = tempfile.mkstemp(prefix='.p6-state-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(canonical(payload) + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


@contextmanager
def _locked(root):
    root.mkdir(parents=True, exist_ok=True)
    with (root / 'finalize.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError('Another P6 finalizer owns this workdir') from error
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _preflight(request, model, *, max_input_tokens, tokenizer):
    from .token_budget import load_tokenizer
    from packages.plugins.memory.src.tei_memory.antigravity_cli import render_prompt

    counter = load_tokenizer(model.identity.get('model', ''), tokenizer)
    wire = render_prompt(request['prompt'], request['data'], request['schema'],
                         output_signature=request['output_signature'])
    count = counter.count(wire) + counter.framing_tokens
    if count > max_input_tokens:
        raise ValueError('Complete P6 model input exceeds max_input_tokens; reduce pairs, never truncate')
    return count


def _preserve_failed_report(row, report):
    """Keep only sanitized transport metadata and the untrusted model output.

    A non-null output does not establish success: the step stays failed and is
    never adopted on resume. Provider headers, credentials and raw error strings
    are deliberately not copied out of the report or exception.
    """
    row['report'] = _report_summary(report)
    if isinstance(report, dict) and report.get('output') is not None:
        response = deepcopy(report['output'])
        response_sha256 = digest(response)
        row.update(response=response, response_sha256=response_sha256)


def _step(root, state, name, request, model, identity, *, max_input_tokens, tokenizer, allow_dispatch=True):
    input_tokens = _preflight(request, model, max_input_tokens=max_input_tokens, tokenizer=tokenizer)
    binding = {'request_sha256': request['request_sha256'], 'request': request, 'model': identity,
               'input_tokens': input_tokens}
    existing = state['steps'].get(name)
    if existing is not None:
        if any(existing.get(key) != value for key, value in binding.items()):
            raise ValueError('A journaled P6 step differs from this exact request/model binding')
        if existing.get('status') != 'completed':
            raise RuntimeError(f'P6 {name} has a {existing.get("status")} dispatch; automatic recall is forbidden')
        if existing.get('response_sha256') != digest(existing.get('response')):
            raise ValueError('Completed P6 response differs from its saved hash')
        return deepcopy(existing['response'])
    if not allow_dispatch:
        raise ValueError('Orphan P6 output has no exact completed reply; a new dispatch is forbidden')
    row = {**deepcopy(binding), 'status': 'dispatched', 'dispatches': 1}
    state['steps'][name] = row
    _save(root / 'state.json', state)
    try:
        report = model(request, root / 'calls' / name)
        if (not isinstance(report, dict) or report.get('success') is False
                or report.get('output') is None):
            row.update(status='failed')
            _preserve_failed_report(row, report)
            _save(root / 'state.json', state)
            raise RuntimeError(f'P6 {name} did not produce a successful response; automatic recall is forbidden')
        response = deepcopy(report['output'])
        row.update(status='completed', response=response, response_sha256=digest(response),
                   report=_report_summary(report))
        _save(root / 'state.json', state)
        return response
    except BaseException as error:
        if row['status'] == 'dispatched':
            row.update(status='failed', error_type=type(error).__name__)
            _preserve_failed_report(row, getattr(error, 'report', None))
            _save(root / 'state.json', state)
        raise


def finalize(export_directory, release, workdir, output, models, *, max_pairs=p6.DEFAULT_MAX_PAIRS,
             min_similarity=.35, candidate_pairs=None, max_source_records=p6.DEFAULT_MAX_SOURCE_RECORDS,
             max_input_characters=p6.DEFAULT_MAX_INPUT_CHARACTERS, max_input_tokens=16000,
             tokenizer='tiktoken:o200k_base'):
    """Execute/resume exactly one bounded candidate batch and export a new snapshot.

    ``models`` accepts StageModel adapters or explicit offline substitutes. The
    result is an immutable artifact; it is never activated. A second pass requires
    a new workdir and the first pass's output as its explicitly selected input.
    """
    if type(max_input_tokens) is not int or max_input_tokens < 1:
        raise ValueError('max_input_tokens must be a positive integer')
    inputs = load_inputs(export_directory, release)
    root, output = Path(workdir).resolve(), Path(output).resolve()
    protected = (inputs['export'], inputs['release'])
    if (any(root == path or root.is_relative_to(path) for path in protected)
            or any(output == path or output.is_relative_to(path) for path in (*protected, root))
            or root.is_relative_to(output)):
        raise ValueError('P6 workdir and new output must be separate and outside their immutable inputs')
    actual, identities = _models(models)
    document, grounding = inputs['document'], inputs['grounding']
    selection = p6.select_candidates(document, max_pairs=max_pairs, min_similarity=min_similarity,
                                     candidate_pairs=candidate_pairs)
    sources = p6.source_payload(inputs['records'], document, selection['pairs'])
    request = p6.build_request(document, selection['pairs'], sources, source_binding=inputs['source_binding'],
                              grounding_ledger=grounding, max_pairs=max_pairs,
                              max_source_records=max_source_records, max_input_characters=max_input_characters)
    binding = {'contract': CONTRACT, 'release_manifest_sha256': inputs['source_binding']['manifest_sha256'],
               'input_manifest_sha256': inputs['input_manifest_sha256'], 'document_sha256': digest(document),
               'grounding_sha256': digest(grounding), 'models': identities, 'request_sha256': request['request_sha256'],
               'selection_sha256': digest(selection), 'max_input_tokens': max_input_tokens, 'tokenizer': tokenizer,
               'output': str(output)}
    with _locked(root):
        state_path = root / 'state.json'
        if state_path.exists():
            state = _read(state_path)
            if state.get('state_sha256') != digest({key: value for key, value in state.items()
                                                     if key != 'state_sha256'}):
                raise ValueError('P6 journal differs from its state hash')
            if state.get('binding') != binding:
                raise ValueError('P6 workdir belongs to different inputs, selection or models')
        else:
            if output.exists():
                raise ValueError('P6 output must be a new immutable directory')
            state = {'contract': CONTRACT, 'binding': binding, 'selection': selection, 'steps': {}}
            _save(state_path, state)
        existing_output = output.exists()
        if existing_output:
            read_artifact(output, EXPORT_CONTRACT)
            metadata = _read(output / 'finalization.json')
            if metadata.get('binding') != binding:
                raise ValueError('Existing P6 output belongs to a different run')
            checkpoint = state.get('output_manifest_sha256')
            if checkpoint is not None:
                if checkpoint != file_sha256(output / 'manifest.json'):
                    raise ValueError('Existing P6 output differs from its journaled manifest hash')
                return metadata
        if selection['pairs']:
            reply = _step(root, state, 'propose', request, actual['propose'], identities['propose'],
                          max_input_tokens=max_input_tokens, tokenizer=tokenizer,
                          allow_dispatch=not existing_output)
        else:
            reply = {'decisions': []}
        review_request = p6.build_review_request(request, reply)
        review_reply = (_step(root, state, 'review', review_request, actual['review'], identities['review'],
                              max_input_tokens=max_input_tokens, tokenizer=tokenizer,
                              allow_dispatch=not existing_output)
                        if review_request is not None else None)
        result = p6.apply_review(request, reply, review_request, review_reply, document, sources,
                                source_binding=inputs['source_binding'], grounding_ledger=grounding)
        projected, projection = remap_grounding(grounding, result)
        quality = audit(result['document'], projected)
        metadata = {'contract': EXPORT_CONTRACT, 'binding': binding,
                    'document_sha256': digest(result['document']), 'grounding_sha256': digest(projected),
                    'counts': result['audit']['counts'], 'model_calls': len(state['steps']),
                    'selection': selection, 'activation': 'not_performed',
                    'token_accounting': {'tokenizer': tokenizer, 'scope': 'exact_serialized_caller_text',
                                         'provider_context_guaranteed': False,
                                         'hidden_wrapper_and_reasoning_counted': False},
                    'semantic_accuracy': 'not_measured', 'scope': 'single_bounded_pair_batch'}
        canonicalization = {'contract': p6.AUDIT_CONTRACT, 'result': result['audit'], 'projection': projection}
        files = {'document.json': _artifact_json(result['document']), 'grounding.json': _artifact_json(projected),
                 'grounding_original.json': inputs['grounding_bytes'],
                 'canonicalization.json': _artifact_json(canonicalization),
                 'quality.json': _artifact_json(quality), 'finalization.json': _artifact_json(metadata)}
        if existing_output:
            if any((output / name).read_bytes() != data for name, data in files.items()):
                raise ValueError('Orphan P6 output differs from deterministic replay of completed replies')
        else:
            write_artifact(output, EXPORT_CONTRACT, files, forbidden=(*protected, root))
        state['output_manifest_sha256'] = file_sha256(output / 'manifest.json')
        state['status'] = 'completed'
        _save(state_path, state)
        return metadata
