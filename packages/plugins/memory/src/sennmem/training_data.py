"""Local, domain-bound training candidates from validated model journals.

Export never calls a model or changes a source journal. Normal means that the
program accepted the complete task (and its independent review, where one is
required); it does not mean human-labelled truth. Rejected and unknown results
can be retained separately for later audit, never mixed into normal examples.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from urllib.parse import quote

from .answer_growth import AnswerRecord, canonical, digest
from .model_journal import atomic_json


FORMAT = 'sennmem-training-candidate-v1'
_SECRET_FIELDS = {'api_key', 'api_key_env', 'authorization', 'password', 'access_token',
                  'refresh_token', 'client_secret', 'private_key'}
_QUEUE_NAMES = {'l1_jobs.sqlite': 'l1', 'association_jobs.sqlite': 'association',
                'bootstrap.sqlite.calls.sqlite': 'bootstrap'}
WIRE_FORMAT = 'sennmem-model-task-wire-v1'
_MODEL_JOIN_FIELDS = ('purpose', 'model', 'reasoning', 'provider', 'public_config_sha256', 'journal_identity')


def _no_credentials(value):
    if isinstance(value, dict):
        if any(str(key).lower() in _SECRET_FIELDS for key in value):
            raise ValueError('Credential-bearing records cannot be exported')
        for item in value.values():
            _no_credentials(item)
    elif isinstance(value, (tuple, list)):
        for item in value:
            _no_credentials(item)


def _scopes(value):
    if value is None:
        return None
    if (not isinstance(value, (list, tuple)) or any(not isinstance(s, str) or (s and not s.strip()) for s in value)
            or len(set(value)) != len(value)):
        raise ValueError('Scopes must be explicit unique strings or null for all scopes')
    return sorted(value)


def _authorized(domain, scopes, expected_domain, allowed_scopes):
    return domain == expected_domain and (allowed_scopes is None or
        scopes is not None and set(scopes) <= set(allowed_scopes))


def _read_only(path):
    # mode=ro permits SQLite to see a live WAL without opening a write connection.
    return sqlite3.connect('file:' + quote(str(Path(path).resolve()), safe='/') + '?mode=ro', uri=True)


def _metadata(task, schema):
    from .model_contracts import contract_metadata
    metadata = contract_metadata(task, schema)
    if metadata is None:
        raise ValueError('Unregistered model tasks cannot enter a training corpus')
    return metadata


def _model_metadata(binding):
    """Keep the selected public model identity, never all provider settings."""
    _no_credentials(binding)
    identity = binding.get('identity') if isinstance(binding, dict) else None
    result = {'binding_sha256': digest(binding)}
    for key in ('token_budget', 'tokenizer'):
        if key in binding:
            result[key] = deepcopy(binding[key])
    if isinstance(identity, str):
        result['journal_identity'] = identity
        return result
    if not isinstance(identity, dict):
        raise ValueError('Model journal lacks an explicit identity')
    purpose, config = identity.get('purpose'), identity.get('config', {})
    settings = config.get('purposes', {}).get(purpose, {})
    result.update(purpose=purpose, model=settings.get('model'), reasoning=settings.get('reasoning'),
                  provider=settings.get('provider'), public_config_sha256=digest(config))
    for key in ('adapter_sha256', 'exploration_prompt_sha256'):
        if key in identity:
            result[key] = identity[key]
    return result


def _source_metadata(event):
    pack = event.source_pack
    return {'base_version': event.base_version, 'navigation_revision': event.navigation_revision,
            'association_revision': event.association_revision, 'event_id': event.id,
            'source_pack_sha256': digest(pack), 'origin': event.origin,
            'records': {table: [{'id': row['id'], 'sha256': digest(row)} for row in pack[table]]
                        for table in ('concepts', 'episodes', 'associations')},
            'locators': pack['locators']}


def _validate_output(output, schema):
    from packages.plugins.memory.src.tei_memory.codex_cli import _check_schema, _validate
    _check_schema(schema)
    _validate(output, schema, schema)


def _logical_request(task, payload):
    data = deepcopy(payload)
    prompt, schema = data.pop('_system_prompt', None), data.pop('_output_schema', None)
    return {'task': task, 'prompt': prompt, 'data': data, 'schema': schema}


def _wire_key(task, request_sha, model, output):
    return digest({'task': task, 'logical_request_sha256': request_sha,
                   'model': {key: model[key] for key in _MODEL_JOIN_FIELDS if key in model},
                   'logical_output_sha256': digest(output)})


def validate_wire_receipt(receipt):
    """Check the paired exact transport/logical packet; never reconstruct prose."""
    if not isinstance(receipt, dict):
        raise ValueError('Wire receipt must be an object')
    value = {key: item for key, item in receipt.items() if key != 'receipt_sha256'}
    if receipt.get('receipt_sha256') != digest(value) or receipt.get('format') != WIRE_FORMAT:
        raise ValueError('Wire receipt format or digest mismatch')
    _no_credentials(receipt)
    task, logical, wire = receipt.get('task'), receipt.get('logical'), receipt.get('wire')
    if (not isinstance(task, str) or not isinstance(logical, dict) or not isinstance(wire, dict)
            or set(logical) != {'prompt', 'data', 'schema', 'output'}
            or set(wire) != set(logical) or not isinstance(logical['prompt'], str)
            or not isinstance(wire['prompt'], str) or not isinstance(receipt.get('model'), dict)
            or not isinstance(logical['data'], dict) or logical['data'].get('task') != task):
        raise ValueError('Malformed paired model wire receipt')
    expected = digest({'task': task, 'prompt': logical['prompt'], 'data': logical['data'], 'schema': logical['schema']})
    if expected != receipt.get('logical_request_sha256'):
        raise ValueError('Wire receipt belongs to another logical request')
    _validate_output(logical['output'], logical['schema'])
    _validate_output(wire['output'], wire['schema'])
    _metadata(task, logical['schema'])
    _validate_reference_pair(logical, wire, receipt.get('reference_map'))
    return receipt


def _validate_reference_pair(logical, wire, reference_map):
    # The codec supplies the one field-aware implementation used at dispatch;
    # training export must not invent a broader string replacement rule.
    from .wire_references import encode_request, decode_output
    wire_data, wire_schema, expected_map = encode_request(logical['data'], logical['schema'])
    if (wire_data != wire['data'] or wire_schema != wire['schema']
            or expected_map != reference_map or decode_output(wire['output'], reference_map) != logical['output']):
        raise ValueError('Logical and wire reference packets do not agree')


def _with_wire(record, receipt):
    logical, wire = receipt['logical'], receipt['wire']
    result = deepcopy(record)
    result.update(input={'task': record['task'], '_system_prompt': wire['prompt'],
                         **wire['data'], '_output_schema': wire['schema']},
                  output=wire['output'], output_schema=wire['schema'], input_representation='model_wire',
                  logical={'input': record['input'], 'output': record['output'], 'output_schema': logical['schema']},
                  reference_map=receipt['reference_map'])
    result['contract'] = _metadata(record['task'], wire['schema'])
    result['provenance']['wire_receipt_sha256'] = receipt['receipt_sha256']
    result['provenance']['logical_request_sha256'] = receipt['logical_request_sha256']
    result['validation']['wire_pair_validated'] = True
    return result


class WireReceiptIndex:
    """Keep only lookup keys/paths in memory, loading each bounded receipt on use."""
    def __init__(self, root):
        self.root = Path(root).resolve()
        if not self.root.is_dir():
            raise ValueError('Model artifact root must exist')
        self.db = sqlite3.connect(':memory:')
        self.db.execute('CREATE TABLE receipts(key TEXT,sha TEXT,path TEXT,PRIMARY KEY(key,sha))')
        self.excluded = {'invalid_wire_receipt': 0, 'missing_wire_receipt': 0, 'ambiguous_wire_receipt': 0}
        for path in self.root.rglob('model_task_receipt.json'):
            if path.is_symlink() or not path.resolve().is_relative_to(self.root):
                continue
            try:
                receipt = validate_wire_receipt(json.loads(path.read_bytes()))
            except (ValueError, TypeError, KeyError):
                self.excluded['invalid_wire_receipt'] += 1
                continue
            key = _wire_key(receipt['task'], receipt['logical_request_sha256'], receipt['model'], receipt['logical']['output'])
            self.db.execute('INSERT OR IGNORE INTO receipts VALUES(?,?,?)', (key, receipt['receipt_sha256'], str(path)))
        self.db.commit()

    def find(self, record):
        request = _logical_request(record['task'], record['input'])
        key = _wire_key(record['task'], digest(request), record['model'], record['output'])
        rows = self.db.execute('SELECT sha,path FROM receipts WHERE key=?', (key,)).fetchall()
        if len(rows) != 1:
            reason = 'missing_wire_receipt' if not rows else 'ambiguous_wire_receipt'
            self.excluded[reason] += 1
            return None
        receipt = validate_wire_receipt(json.loads(Path(rows[0][1]).read_bytes()))
        if receipt['receipt_sha256'] != rows[0][0]:
            raise ValueError('Wire receipt changed during training export')
        provenance = receipt.get('provenance')
        if provenance is not None and (provenance.get('domain') != record['domain']
                or _scopes(provenance.get('scopes')) != _scopes(record['scopes'])
                or provenance.get('base_version') != record['provenance']['base_version']):
            self.excluded['missing_wire_receipt'] += 1
            return None
        return receipt

    def close(self):
        self.db.close()


def _normal_job(lane, status, outcome):
    if status != 'completed' or not isinstance(outcome, dict):
        return False
    if outcome.get('rejected') or outcome.get('deferred') or outcome.get('unknown'):
        return False
    if lane == 'bootstrap' and outcome.get('unknown') is not False:
        return False
    return True


def _queue_rows(path, lane):
    """Copy one consistent bounded job, then release the live queue read lock."""
    with closing(_read_only(path)) as db:
        actual = db.execute('SELECT lane FROM metadata').fetchall()
        if actual != [(lane,)]:
            raise ValueError('Training source queue has a different lane')
    cursor = 0
    while True:
        with closing(_read_only(path)) as db:
            db.execute('BEGIN')
            job = db.execute('SELECT rowid,id,event,status,outcome FROM jobs WHERE rowid>? ORDER BY rowid LIMIT 1',
                             (cursor,)).fetchone()
            if job is None:
                return
            cursor, *fields = job
            steps = db.execute('SELECT stage,request_digest,request,status,response FROM steps '
                               'WHERE job_id=? ORDER BY rowid', (fields[0],)).fetchall()
        for step in steps:
            yield (*fields, *step)


def queue_records(path, *, lane, domain, allowed_scopes, include_audit=False):
    """Stream completed logical calls; program checkpoints are never examples."""
    for job_id, encoded, status, outcome_text, stage, request_sha, request_text, step_status, response_text in _queue_rows(path, lane):
        event = AnswerRecord(encoded)
        if event.id != job_id:
            raise ValueError('Training source event digest mismatch')
        if not _authorized(event.domain, event.scopes, domain, allowed_scopes):
            continue
        if step_status != 'completed' or response_text is None:
            continue  # Never synthesize outputs for failed or unknown calls.
        request, output = json.loads(request_text), json.loads(response_text)
        if digest(request) != request_sha:
            raise ValueError('Training source request digest mismatch')
        if not isinstance(request, dict) or set(request) != {'model', 'payload'}:
            raise ValueError('Malformed model call journal')
        payload = request['payload']
        if not isinstance(payload, dict) or not isinstance(payload.get('task'), str):
            continue  # Program-owned publication/cursor checkpoints.
        task, schema = payload['task'], payload.get('_output_schema')
        metadata = _metadata(task, schema)
        outcome = json.loads(outcome_text) if outcome_text is not None else None
        clean = _normal_job(lane, status, outcome) and metadata.get('active') is True
        if isinstance(output, dict) and (output.get('unknown') is True or output.get('approved') is False):
            clean = False
        schema_valid = True
        try:
            _validate_output(output, schema)
        except (ValueError, TypeError, KeyError):
            schema_valid, clean = False, False
        if not clean and not include_audit:
            continue
        _no_credentials(payload)
        _no_credentials(output)
        review = ('independent_model_approved' if lane in ('l1', 'association') and clean
                  and (outcome.get('accepted') or output.get('approved')) else
                  'not_independently_reviewed' if lane == 'bootstrap' else
                  'no_change' if clean else 'not_fully_accepted')
        yield {'format': FORMAT, 'task': task, 'contract': metadata,
            'domain': event.domain, 'scopes': event.scopes, 'bucket': 'normal' if clean else 'audit',
            'input': payload, 'output': output, 'input_representation': 'logical_request',
            'model': _model_metadata(request['model']),
            'provenance': {**_source_metadata(event), 'lane': lane, 'stage': stage,
                'journal_request_sha256': request_sha},
            'validation': {'schema_valid': schema_valid, 'consumer_accepted': clean,
                'job_status': status, 'job_outcome': outcome, 'review_status': review,
                'semantic_ground_truth': False, 'human_reviewed': False}}


def record_validated_call(path, *, task, payload, output, schema, model, provenance,
                          validation='consumer_accepted', review_status='not_applicable', wire_receipt=None):
    """Write a retrieval consumer's immutable receipt after it accepts a result.

    Callers must supply the actual authorized domain, scopes and pinned base
    version. A successful HTTP/CLI reply alone is not consumer acceptance.
    The helper is opt-in and never exports or uploads data automatically.
    """
    if validation not in ('consumer_accepted', 'consumer_rejected', 'schema_valid') or not isinstance(review_status, str):
        raise ValueError('Validation status must be explicit')
    if (not isinstance(provenance, dict) or not isinstance(provenance.get('domain'), str)
            or not provenance['domain'].strip() or not isinstance(provenance.get('base_version'), str)
            or not provenance['base_version'].strip() or 'scopes' not in provenance):
        raise ValueError('Validated model receipts need domain, scopes and pinned base version')
    scopes = _scopes(provenance['scopes'])
    _validate_output(output, schema)
    metadata = _metadata(task, schema)
    navigation = task in {'select_memory_directories', 'select_memory_entries', 'select_memory_navigation_entries',
                         'explore_two_layer_memory', 'assess_exploration_frontier'}
    if validation == 'schema_valid' and not navigation:
        raise ValueError('Schema-only normal examples are restricted to navigation tasks')
    if task in {'explore_two_layer_memory', 'assess_exploration_frontier'}:
        from .policies import validate_exploration_response
        validate_exploration_response(output, payload, node_decision=task == 'explore_two_layer_memory')
    bucket = ('navigation_schema_valid' if validation == 'schema_valid' else
              'normal' if validation == 'consumer_accepted' else 'audit')
    if metadata.get('active') is not True:
        bucket = 'audit'
    value = {'format': FORMAT, 'task': task, 'contract': metadata,
        'domain': provenance['domain'], 'scopes': scopes,
        'bucket': bucket,
        'input': deepcopy(payload), 'output': deepcopy(output), 'output_schema': deepcopy(schema),
        'input_representation': 'logical_request',
        'model': deepcopy(model), 'provenance': deepcopy(provenance),
        'validation': {'schema_valid': True,
            'consumer_accepted': None if validation == 'schema_valid' else validation == 'consumer_accepted',
            'navigation_only': navigation, 'status': validation,
            'review_status': review_status, 'semantic_ground_truth': False, 'human_reviewed': False}}
    if wire_receipt is not None:
        validate_wire_receipt(wire_receipt)
        logical_request = _logical_request(task, {**payload, '_output_schema': schema})
        if (wire_receipt['task'] != task or digest(logical_request) != wire_receipt['logical_request_sha256']
                or wire_receipt['logical']['output'] != output
                or any(wire_receipt['model'].get(key) != model[key] for key in _MODEL_JOIN_FIELDS if key in model)):
            raise ValueError('Training receipt does not belong to the supplied logical task/model')
        bound = wire_receipt.get('provenance')
        if bound is not None and any(bound.get(key) != provenance.get(key) for key in ('domain', 'scopes', 'base_version')):
            raise ValueError('Training wire receipt belongs to another authorized source')
        value = _with_wire(value, wire_receipt)
    _no_credentials(value)
    receipt = {'record': value, 'record_sha256': digest(value)}
    path = Path(path)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)
    target = path / (receipt['record_sha256'] + '.json')
    if target.exists():
        if json.loads(target.read_text()) != receipt:
            raise ValueError('Validated model receipt collision')
    else:
        atomic_json(target, receipt)
    return target


def receipt_records(path, *, domain, allowed_scopes, include_audit=False):
    for target in sorted(Path(path).glob('*.json')):
        receipt = json.loads(target.read_bytes())
        if not isinstance(receipt, dict) or set(receipt) != {'record', 'record_sha256'}:
            raise ValueError('Unexpected file in validated model receipt directory')
        value = receipt['record']
        if digest(value) != receipt['record_sha256'] or target.stem != receipt['record_sha256']:
            raise ValueError('Validated model receipt digest mismatch')
        if value.get('format') != FORMAT:
            raise ValueError('Unsupported training candidate contract')
        if not _authorized(value.get('domain'), value.get('scopes'), domain, allowed_scopes):
            continue
        if value.get('bucket') == 'audit' and not include_audit:
            continue
        _no_credentials(value)
        _metadata(value['task'], value['output_schema'])
        _validate_output(value['output'], value['output_schema'])
        if value.get('input_representation') == 'model_wire':
            logical = value['logical']
            _validate_reference_pair(
                {'data': _logical_request(value['task'], logical['input'])['data'],
                 'schema': logical['output_schema'], 'output': logical['output']},
                {'data': _logical_request(value['task'], value['input'])['data'],
                 'schema': value['output_schema'], 'output': value['output']}, value['reference_map'])
        yield value


class TrainingCorpus:
    """Dedupe in SQLite, publish immutable task-specific JSONL shards atomically."""
    def __init__(self, root, *, domain, allowed_scopes=None):
        if not isinstance(domain, str) or not domain.strip():
            raise ValueError('An explicit memory domain is required')
        self.root, self.domain, self.allowed_scopes = Path(root).resolve(), domain, _scopes(allowed_scopes)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.root.chmod(0o700)
        self.path = self.root / 'catalog.sqlite'
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript('''CREATE TABLE IF NOT EXISTS metadata(binding TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS samples(id TEXT PRIMARY KEY,task TEXT NOT NULL,
                    bucket TEXT NOT NULL,record TEXT NOT NULL,shard TEXT);
                CREATE TABLE IF NOT EXISTS shards(path TEXT PRIMARY KEY,sha256 TEXT NOT NULL,
                    rows INTEGER NOT NULL,task TEXT NOT NULL,bucket TEXT NOT NULL);''')
            binding = canonical({'format': FORMAT, 'domain': domain, 'allowed_scopes': self.allowed_scopes})
            old = db.execute('SELECT binding FROM metadata').fetchall()
            if old and old != [(binding,)]:
                raise ValueError('Training corpus is bound to another domain or authorization')
            if not old:
                db.execute('INSERT INTO metadata VALUES(?)', (binding,))
        self.path.chmod(0o600)

    def add(self, record):
        _no_credentials(record)
        validation = record.get('validation', {})
        if (record.get('format') != FORMAT or validation.get('semantic_ground_truth') is not False
                or validation.get('human_reviewed') is not False):
            raise ValueError('Training candidates cannot claim semantic or human gold')
        if record.get('bucket') == 'normal' and (validation.get('schema_valid') is not True
                or validation.get('consumer_accepted') is not True):
            raise ValueError('Normal training candidates require validated consumer acceptance')
        if record.get('bucket') == 'navigation_schema_valid' and (
                validation.get('schema_valid') is not True or validation.get('navigation_only') is not True
                or validation.get('consumer_accepted') is not None):
            raise ValueError('Navigation-only candidates must preserve their limited validation status')
        if not _authorized(record['domain'], record['scopes'], self.domain, self.allowed_scopes):
            raise ValueError('Training record exceeds this corpus authorization')
        task, bucket = record['task'], record['bucket']
        if (not isinstance(task, str) or not task.isascii() or not task.replace('_', '').isalnum()
                or bucket not in ('normal', 'audit', 'navigation_schema_valid')):
            raise ValueError('Invalid training task or bucket')
        identifier, encoded = digest(record), canonical(record)
        with closing(sqlite3.connect(self.path)) as db, db:
            row = db.execute('SELECT record FROM samples WHERE id=?', (identifier,)).fetchone()
            if row is not None:
                if row[0] != encoded:
                    raise ValueError('Training record digest collision')
                return False
            db.execute('INSERT INTO samples VALUES(?,?,?,?,NULL)', (identifier, task, bucket, encoded))
        return True

    def flush(self, *, shard_size=100):
        if type(shard_size) is not int or not 1 <= shard_size <= 1000:
            raise ValueError('shard_size must be in 1..1000')
        published = 0
        with closing(sqlite3.connect(self.path)) as db:
            while True:
                # The transaction serializes exporters and makes a crash after
                # file publication recover the same content-addressed shard.
                db.execute('BEGIN IMMEDIATE')
                group = db.execute('SELECT task,bucket FROM samples WHERE shard IS NULL ORDER BY rowid LIMIT 1').fetchone()
                if group is None:
                    db.commit()
                    break
                task, bucket = group
                rows = db.execute('SELECT id,record FROM samples WHERE shard IS NULL AND task=? AND bucket=? '
                                  'ORDER BY rowid LIMIT ?', (task, bucket, shard_size)).fetchall()
                content = ''.join(canonical({'id': key, **json.loads(value)}) + '\n' for key, value in rows).encode()
                sha = hashlib.sha256(content).hexdigest()
                relative = f'{bucket}/{task}/{sha}.jsonl'
                target = self.root / relative
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                target.parent.chmod(0o700)
                target.parent.parent.chmod(0o700)
                if target.exists():
                    if target.read_bytes() != content:
                        db.rollback()
                        raise ValueError('Immutable training shard was modified')
                else:
                    temporary = target.with_suffix('.tmp')
                    try:
                        with temporary.open('wb') as stream:
                            os.chmod(temporary, 0o600)
                            stream.write(content)
                            stream.flush()
                            os.fsync(stream.fileno())
                        os.replace(temporary, target)
                    finally:
                        temporary.unlink(missing_ok=True)
                db.execute('INSERT OR IGNORE INTO shards VALUES(?,?,?,?,?)', (relative, sha, len(rows), task, bucket))
                db.executemany('UPDATE samples SET shard=? WHERE id=?', [(relative, key) for key, _ in rows])
                db.commit()
                published += 1
        return published

    def manifest(self):
        with closing(sqlite3.connect(self.path)) as db:
            counts = [{'task': task, 'bucket': bucket, 'records': count} for task, bucket, count in
                      db.execute('SELECT task,bucket,COUNT(*) FROM samples GROUP BY task,bucket ORDER BY bucket,task')]
            shards = [{'path': path, 'sha256': sha, 'records': rows, 'task': task, 'bucket': bucket}
                      for path, sha, rows, task, bucket in db.execute('SELECT * FROM shards ORDER BY path')]
        result = {'format': FORMAT, 'domain': self.domain, 'allowed_scopes': self.allowed_scopes,
                  'semantic_ground_truth': False, 'human_reviewed': False, 'counts': counts, 'shards': shards}
        atomic_json(self.root / 'manifest.json', result)
        return result


def export_training_data(*, output, domain, allowed_scopes=None, state_root=None, receipts_root=None,
                         model_artifacts=None, include_audit=False, shard_size=100):
    if state_root is None and receipts_root is None:
        raise ValueError('Supply answer state or validated model receipts')
    destination = Path(output).resolve()
    for source in (state_root, receipts_root, model_artifacts):
        if source is not None and (destination == Path(source).resolve()
                or destination.is_relative_to(Path(source).resolve()) or Path(source).resolve().is_relative_to(destination)):
            raise ValueError('Training output must be separate from immutable source journals')
    corpus = TrainingCorpus(destination, domain=domain, allowed_scopes=allowed_scopes)
    wires = WireReceiptIndex(model_artifacts) if model_artifacts is not None else None
    added = 0
    try:
        if state_root is not None:
            state = Path(state_root)
            binding = state / 'binding.json'
            if binding.exists() and json.loads(binding.read_bytes()).get('domain') != domain:
                raise ValueError('Growth state belongs to another domain')
            for name, lane in _QUEUE_NAMES.items():
                path = state / name
                if path.exists():
                    for record in queue_records(path, lane=lane, domain=domain, allowed_scopes=corpus.allowed_scopes,
                                                include_audit=include_audit):
                        if wires is not None:
                            receipt = wires.find(record)
                            if receipt is None:
                                if not include_audit:
                                    continue
                                record['bucket'] = 'audit'
                                record['validation'].update(wire_pair_validated=False,
                                    training_exclusion_reason='No unique validated wire receipt')
                            else:
                                record = _with_wire(record, receipt)
                        added += corpus.add(record)
        if receipts_root is not None:
            for record in receipt_records(receipts_root, domain=domain, allowed_scopes=corpus.allowed_scopes,
                                          include_audit=include_audit):
                added += corpus.add(record)
    finally:
        if wires is not None:
            wires.close()
    shards = corpus.flush(shard_size=shard_size)
    return {**corpus.manifest(), 'added': added, 'new_shards': shards, 'output': str(destination),
            'wire_exclusions': wires.excluded if wires is not None else None}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path)
    parser.add_argument('--receipts', type=Path)
    parser.add_argument('--model-artifacts', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--domain', required=True)
    scopes = parser.add_mutually_exclusive_group(required=True)
    scopes.add_argument('--all-scopes', action='store_true')
    scopes.add_argument('--scope', action='append')
    parser.add_argument('--include-audit', action='store_true')
    parser.add_argument('--shard-size', type=int, default=100)
    args = parser.parse_args(argv)
    result = export_training_data(output=args.output, domain=args.domain, allowed_scopes=args.scope,
        state_root=args.state, receipts_root=args.receipts, model_artifacts=args.model_artifacts,
        include_audit=args.include_audit, shard_size=args.shard_size)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
