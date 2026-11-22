"""Immutable answer triggers and two independently recoverable maintenance queues.

An answer describes a retrieval need. Only the captured, verified L2 records
are evidence. Queue files are deliberately separate: one lane never commits,
rolls back, or approves work in the other lane.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from uuid import uuid4

from .sidecar import stamp_sidecar, validate_existing_sidecar
from .types import Association, Concept, Episode


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def _text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{field} must be nonempty text')


@dataclass(frozen=True)
class AnswerRecord:
    """Canonical JSON is the storage: callers cannot mutate nested evidence."""
    _encoded: str

    def __post_init__(self):
        value = json.loads(self._encoded)
        fields = {'contract', 'base_version', 'domain', 'scopes', 'navigation_revision',
                  'association_revision', 'questions', 'answer', 'source_pack', 'gaps', 'origin'}
        if not isinstance(value, dict) or set(value) != fields or value['contract'] != 'answer-growth-v1':
            raise ValueError('Invalid answer event contract')
        for key in ('base_version', 'domain', 'origin'):
            _text(value[key], key)
        if not isinstance(value['answer'], str):
            raise ValueError('Answer must be text, including an explicit empty failed answer')
        revision = value['navigation_revision']
        if not ((type(revision) is int and revision >= 0) or (isinstance(revision, str) and revision.strip())):
            raise ValueError('Navigation revision must be a nonnegative integer or immutable identity')
        if type(value['association_revision']) is not int or value['association_revision'] < 0:
            raise ValueError('Association revision must be a nonnegative integer')
        scopes = value['scopes']
        if scopes is not None and (not isinstance(scopes, list) or any(not isinstance(s, str) or (s and not s.strip()) for s in scopes)
                                   or scopes != sorted(set(scopes))):
            raise ValueError('Answer scopes must be null or sorted unique scope strings')
        if (not isinstance(value['questions'], list) or not value['questions']
                or any(not isinstance(q, str) or not q.strip() for q in value['questions'])):
            raise ValueError('Answer needs complete nonempty questions')
        if not isinstance(value['gaps'], list) or any(not isinstance(g, dict) for g in value['gaps']):
            raise ValueError('Answer gaps must be objects')
        pack = value['source_pack']
        if not isinstance(pack, dict) or set(pack) != {'concepts', 'episodes', 'associations', 'locators'}:
            raise ValueError('Answer source pack needs concepts, episodes, associations and locators')
        records = {}
        for key, cls in (('concepts', Concept), ('episodes', Episode), ('associations', Association)):
            if not isinstance(pack[key], list):
                raise ValueError('Source collections must be arrays')
            try:
                rows = [cls(**row) for row in pack[key]]
            except (TypeError, AttributeError) as error:
                raise ValueError('Malformed answer source record') from error
            if len({r.id for r in rows}) != len(rows):
                raise ValueError('Duplicate answer source IDs')
            records[key] = {r.id for r in rows}
        for row in pack['associations']:
            if row['concept_id'] not in records['concepts'] or row['episode_id'] not in records['episodes']:
                raise ValueError('Every captured Association needs both complete endpoints')
        if not isinstance(pack['locators'], dict):
            raise ValueError('Source locators must be an object')
        if self._encoded != canonical(value):
            raise ValueError('Answer event must use canonical encoding')

    @classmethod
    def create(cls, *, base_version, domain, scopes=None, navigation_revision=0,
               association_revision=0, questions, answer, source_pack, gaps=(), origin='answer'):
        return cls(canonical({'contract': 'answer-growth-v1', 'base_version': base_version,
            'domain': domain, 'scopes': None if scopes is None else sorted(set(scopes)),
            'navigation_revision': navigation_revision, 'association_revision': association_revision,
            'questions': list(questions), 'answer': answer, 'source_pack': source_pack,
            'gaps': list(gaps), 'origin': origin}))

    @classmethod
    def from_dict(cls, value):
        return cls(canonical(value))

    @property
    def id(self):
        return hashlib.sha256(self._encoded.encode()).hexdigest()

    def to_dict(self):
        return json.loads(self._encoded)

    def __getattr__(self, name):
        if name.startswith('_'):
            raise AttributeError(name)
        value = self.to_dict()
        if name not in value:
            raise AttributeError(name)
        result = value[name]
        return tuple(result) if name == 'scopes' and result is not None else result

    def verify_sources(self, store, *, check_associations=False):
        """Check exact C/E facts in the already authorized view, not another lane's head."""
        binding = self.source_pack['locators'].get('release_binding')
        if binding is not None and binding != getattr(store, 'release_binding', None):
            raise ValueError('Answer evidence belongs to a different release/catalog provenance')
        guard = getattr(store, 'assert_unchanged', None)
        if guard is not None:
            guard()
        for table, getter in (('concepts', store.get_concept), ('episodes', store.get_episode)):
            for row in self.source_pack[table]:
                try:
                    current = asdict(getter(row['id']))
                except KeyError as error:
                    raise ValueError('Answer evidence is absent or outside the authorized scope') from error
                if current != row:
                    raise ValueError('Answer source fact changed since capture')
        if check_associations:
            current = {row.id: asdict(row) for row in store.associations()}
            if any(current.get(row['id']) != row for row in self.source_pack['associations']):
                raise ValueError('A cited Association dependency changed since capture')
        if guard is not None:
            guard()
        return True


def compact_locator(locator):
    """Bind full on-disk provenance without repeating paths and citation spans."""
    if not isinstance(locator, dict):
        return {'locator_sha256': digest(locator)}
    return {**{key: locator[key] for key in ('block', 'original_id')
               if locator.get(key) is not None}, 'locator_sha256': digest(locator)}


def semantic_source_pack(event, *, include_associations=True):
    """L2 semantic records plus exact locators; raw Episode prose stays on disk."""
    pack = event.source_pack
    result = {'locators': {key: compact_locator(value) for key, value in pack['locators'].items()},
              'authority': 'published L2 records; answer and questions are not proof'}
    for table in ('concepts', 'episodes', 'associations'):
        result[table] = []
        if table == 'associations' and not include_associations:
            result['association_context'] = {'included': False, 'count': len(pack[table]),
                'reason': 'This task uses complete Concept/Episode facts; Association changes use an independent task.'}
            continue
        for original in pack[table]:
            row = dict(original)
            row.pop('source_text', None)
            row.pop('source', None)  # Original provenance remains bound by the exact record hash.
            result[table].append({'record': row, 'record_sha256': digest(original)})
    return result


def check_event_scope(event, *, base_version, domain=None, allowed_scopes=None):
    if event.base_version != base_version:
        raise ValueError('Answer event belongs to a different immutable base release')
    if domain is not None and event.domain != domain:
        raise ValueError('Answer event belongs to another memory domain')
    if allowed_scopes is not None and (event.scopes is None or not set(event.scopes) <= set(allowed_scopes)):
        raise ValueError('Answer event exceeds the worker source authorization')


def _initialize(path, expected, sql):
    path = Path(path)
    validate_existing_sidecar(path, expected)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(sql)
    path.chmod(0o600)
    stamp_sidecar(path, expected)
    return path


class AnswerEventStore:
    def __init__(self, path):
        self.path = _initialize(path, {'events': {'id', 'event'}},
                               'CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY,event TEXT NOT NULL);')

    def record(self, event):
        if not isinstance(event, AnswerRecord):
            raise TypeError('Only validated immutable AnswerRecords may be recorded')
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('INSERT OR IGNORE INTO events VALUES(?,?)', (event.id, event._encoded))
            if db.execute('SELECT event FROM events WHERE id=?', (event.id,)).fetchone()[0] != event._encoded:
                raise ValueError('Answer event ID collision')
        return event.id

    def get(self, event_id):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('SELECT event FROM events WHERE id=?', (event_id,)).fetchone()
        if row is None:
            raise KeyError(event_id)
        event = AnswerRecord(row[0])
        if event.id != event_id:
            raise ValueError('Answer event digest mismatch')
        return event

    def events(self):
        # Close each read before yielding: fanout can write to the event store,
        # and a long-lived cursor would hold its SQLite read transaction open.
        cursor = 0
        while True:
            with closing(sqlite3.connect(self.path)) as db:
                row = db.execute('SELECT rowid,id,event FROM events WHERE rowid>? ORDER BY rowid LIMIT 1',
                                 (cursor,)).fetchone()
            if row is None:
                return
            cursor, identifier, encoded = row
            event = AnswerRecord(encoded)
            if identifier != event.id:
                raise ValueError('Answer event digest mismatch')
            yield event


class UnknownOutcomeError(RuntimeError):
    """A dispatched call cannot be silently repeated after a crash."""


class RateLimitedOutcome(RuntimeError):
    """A proved service throttle leaves this exact request queued for admission."""
    def __init__(self, stage, *, receipt=None):
        self.stage, self.receipt = stage, receipt
        super().__init__('Service rate limit; the unchanged request remains queued')


class NotDispatchedOutcome(RuntimeError):
    """Transport proved that this unchanged request never reached dispatch."""
    def __init__(self, stage, *, receipt=None):
        self.stage, self.receipt = stage, receipt
        super().__init__('Execution slice ended before dispatch; the unchanged request remains queued')


def _not_dispatched_report(report):
    return (isinstance(report, dict) and report.get('cancelled_before_dispatch') is True
            and report.get('attempts') == [] and report.get('error_kind') == 'cancelled'
            and report.get('success') is not True and report.get('output') is None)


def _rate_limit_attempt(report):
    """Only terminal transport throttle controls authorize another dispatch."""
    if not isinstance(report, dict) or report.get('success') is True or report.get('output') is not None:
        return None
    attempts = report.get('attempts')
    if not isinstance(attempts, list) or not attempts or not isinstance(attempts[-1], dict):
        return None
    terminal = attempts[-1]
    if (terminal.get('rate_limited') is not True or terminal.get('transient') is not True
            or terminal.get('error_kind') not in {'cli_error', 'http_error', 'service_error'}
            or terminal.get('success') is True or terminal.get('schema_valid') is True
            or terminal.get('output') is not None
            or report.get('error_kind') != terminal['error_kind']):
        return None
    return terminal


def _process_start(pid):
    try:
        return Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[19]
    except (OSError, IndexError):
        return None


class GrowthQueue:
    """Each lane owns a separate SQLite file and its own call journal."""
    def __init__(self, path, *, lane):
        if lane not in ('l1', 'association', 'bootstrap'):
            raise ValueError('Unknown growth queue lane')
        self.lane = lane
        self.owner = f'{os.getpid()}:{_process_start(os.getpid())}:{uuid4().hex}'
        self.path = _initialize(path, {
            'metadata': {'lane'}, 'jobs': {'id', 'event', 'status', 'owner', 'outcome'},
            'steps': {'job_id', 'stage', 'request_digest', 'request', 'status', 'response', 'error_type'}}, '''
            CREATE TABLE IF NOT EXISTS metadata(lane TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,event TEXT NOT NULL,status TEXT NOT NULL,
                owner TEXT,outcome TEXT);
            CREATE TABLE IF NOT EXISTS steps(job_id TEXT NOT NULL,stage TEXT NOT NULL,
                request_digest TEXT NOT NULL,request TEXT NOT NULL,status TEXT NOT NULL,response TEXT,error_type TEXT,
                PRIMARY KEY(job_id,stage));
            ''')
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            rows = db.execute('SELECT lane FROM metadata').fetchall()
            if rows and rows != [(lane,)]:
                raise ValueError('Maintenance lane files must be isolated')
            db.execute('INSERT OR IGNORE INTO metadata VALUES(?)', (lane,))

    def submit(self, event):
        if not isinstance(event, AnswerRecord):
            raise TypeError('Queue requires an immutable AnswerRecord')
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('INSERT OR IGNORE INTO jobs VALUES(?,?,\'pending\',NULL,NULL)', (event.id, event._encoded))
            if db.execute('SELECT event FROM jobs WHERE id=?', (event.id,)).fetchone()[0] != event._encoded:
                raise ValueError('Queue event ID collision')
        return event.id

    def claim(self, *, job_id=None):
        if job_id is not None:
            _text(job_id, 'Requested job ID')
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            query = "SELECT id,event,status,owner FROM jobs WHERE status IN ('pending','running')"
            parameters = ()
            if job_id is not None:
                query += ' AND id=?'
                parameters = (job_id,)
            query += ' ORDER BY rowid'
            for identifier, encoded, status, owner in db.execute(
                    query, parameters):
                if status == 'running':
                    try:
                        pid, started, _ = owner.split(':', 2)
                        alive = _process_start(int(pid)) == started
                    except (TypeError, ValueError):
                        alive = False
                    if alive:
                        continue
                event = AnswerRecord(encoded)
                if event.id != identifier:
                    raise ValueError('Queue event digest mismatch')
                db.execute("UPDATE jobs SET status='running',owner=? WHERE id=?", (self.owner, identifier))
                return identifier, event
        return None

    def step(self, job_id, stage, request, model):
        _text(stage, 'Call stage')
        binding = {'model': _model_binding(model), 'payload': request}
        encoded, request_digest = canonical(binding), digest(binding)
        retrying_rate_limit, prior_error_type = False, None
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            owned = db.execute('SELECT status,owner FROM jobs WHERE id=?', (job_id,)).fetchone()
            if owned != ('running', self.owner):
                raise ValueError('Call journal requires this worker to own the running job')
            row = db.execute('SELECT request_digest,status,response,error_type FROM steps WHERE job_id=? AND stage=?',
                             (job_id, stage)).fetchone()
            if row:
                if row[0] != request_digest:
                    raise ValueError('A journaled model request changed; exact reuse is required')
                if row[1] == 'completed':
                    return json.loads(row[2])
                if row[1] not in ('retryable_rate_limit', 'retryable_not_dispatched'):
                    raise UnknownOutcomeError('A dispatched or failed model call requires explicit recovery; no automatic replay')
                retrying_rate_limit = row[1] == 'retryable_rate_limit'
                prior_error_type = row[3]
                pending_error = RateLimitedOutcome if retrying_rate_limit else NotDispatchedOutcome
                # A yielded time slice must not poison a previously proved
                # throttle as an unknown dispatch before network admission.
                from .execution import get_current_execution, ExecutionStopped
                execution = get_current_execution()
                if execution is not None:
                    try:
                        execution.checkpoint()
                    except ExecutionStopped:
                        raise pending_error(stage)
                    if execution.calls >= execution.limits.model_calls:
                        raise pending_error(stage)
                db.execute("UPDATE steps SET status='dispatched' WHERE job_id=? AND stage=?", (job_id, stage))
            else:
                db.execute('INSERT INTO steps VALUES(?,?,?,?,\'dispatched\',NULL,NULL)',
                           (job_id, stage, request_digest, encoded))
        try:
            reply = model.request(request) if hasattr(model, 'request') else model(request)
            response = canonical(reply)
        except BaseException as error:
            report = getattr(error, 'report', None)
            not_dispatched = _not_dispatched_report(report)
            cancelled_wait = retrying_rate_limit and not_dispatched
            throttled = _rate_limit_attempt(report) is not None
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute('BEGIN IMMEDIATE')
                receipt = (self._save_rate_limit_failure(db, job_id, stage, request_digest, report,
                                                       type(error).__name__, recovery=False)
                           if throttled else None)
                if not_dispatched and not cancelled_wait:
                    receipt = self._save_retryable_failure(db, job_id, stage, request_digest, report,
                        type(error).__name__, recovery=False, not_dispatched=True)
                db.execute("UPDATE steps SET status=?,error_type=? WHERE job_id=? AND stage=?",
                           ('retryable_rate_limit' if throttled or cancelled_wait else
                            'retryable_not_dispatched' if not_dispatched else 'failed',
                            prior_error_type if cancelled_wait else type(error).__name__, job_id, stage))
            if throttled or cancelled_wait:
                raise RateLimitedOutcome(stage, receipt=receipt) from error
            if not_dispatched:
                raise NotDispatchedOutcome(stage, receipt=receipt) from error
            raise
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE steps SET status='completed',response=?,error_type=NULL WHERE job_id=? AND stage=?",
                       (response, job_id, stage))
        return json.loads(response)

    def _save_rate_limit_failure(self, db, job_id, stage, request_digest, report, error_type, *, recovery):
        return self._save_retryable_failure(db, job_id, stage, request_digest, report, error_type,
                                            recovery=recovery, not_dispatched=False)

    def _save_retryable_failure(self, db, job_id, stage, request_digest, report, error_type, *, recovery,
                                not_dispatched):
        from .model_journal import atomic_json
        terminal = _rate_limit_attempt(report)
        if (not_dispatched and not _not_dispatched_report(report)) or (not not_dispatched and terminal is None):
            raise ValueError('Retryable failures require structured transport proof of throttling or no dispatch')
        job = db.execute('SELECT id,event,status,owner,outcome FROM jobs WHERE id=?', (job_id,)).fetchone()
        step = db.execute('SELECT job_id,stage,request_digest,request,status,response,error_type FROM steps '
                          'WHERE job_id=? AND stage=?', (job_id, stage)).fetchone()
        if job is None or step is None or step[2] != request_digest:
            raise ValueError('Rate-limit receipt requires the exact existing request binding')
        root = Path(str(self.path) + ('.not-dispatched' if not_dispatched else '.rate-limits'))
        folder = root / job_id / digest(stage)
        for directory in (root, root / job_id, folder):
            directory.mkdir(mode=0o700, exist_ok=True)
            directory.chmod(0o700)
        record = {'format': ('sennmem-growth-not-dispatched-v1' if not_dispatched else 'sennmem-growth-rate-limit-v1'),
            'job_id': job_id, 'stage': stage,
            'request_digest': request_digest, 'error_type': error_type, 'explicit_recovery': recovery,
            'attempt_number': len(list(folder.glob('*.json'))) + 1,
            'report_path': report.get('report_path'), 'report_sha256': digest(report),
            'terminal_attempt': {key: terminal[key] for key in (
                'attempt', 'error_kind', 'rate_limited', 'transient', 'http_status', 'returncode',
                'success', 'schema_valid', 'output_characters_received', 'retry_after_seconds') if key in (terminal or {})},
            'previous_job': dict(zip(('id', 'event', 'status', 'owner', 'outcome'), job)),
            'previous_step': dict(zip(('job_id', 'stage', 'request_digest', 'request', 'status', 'response', 'error_type'), step))}
        if not_dispatched:
            record['no_dispatch_proof'] = {'cancelled_before_dispatch': True, 'attempts': [], 'error_kind': 'cancelled'}
        target = folder / f"{record['attempt_number']:06d}-{uuid4().hex}.json"
        atomic_json(target, {'record': record, 'record_sha256': digest(record)})
        descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        return str(target)

    def recover_rate_limit(self, job_id, stage, *, request_digest, report):
        """Explicit recovery hook after an external audit matches old wire evidence.

        Merely reopening a queue never invokes this. The caller must prove the
        report belongs to the exact historical request before choosing to apply.
        """
        if _rate_limit_attempt(report) is None:
            raise ValueError('Historical recovery requires a terminal structured transport throttle')
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            job = db.execute('SELECT status,owner FROM jobs WHERE id=?', (job_id,)).fetchone()
            step = db.execute('SELECT status,error_type,request_digest FROM steps WHERE job_id=? AND stage=?',
                              (job_id, stage)).fetchone()
            if job != ('failed', None) or step is None or step[0] != 'failed' or step[2] != request_digest:
                raise ValueError('Explicit rate-limit recovery requires an exact failed job and stage')
            receipt = self._save_rate_limit_failure(db, job_id, stage, request_digest, report,
                                                    step[1], recovery=True)
            db.execute("UPDATE steps SET status='retryable_rate_limit' WHERE job_id=? AND stage=?", (job_id, stage))
            outcome = {'status': 'rate_limited', 'stage': stage, 'recovery_receipt': receipt}
            db.execute("UPDATE jobs SET status='pending',owner=NULL,outcome=? WHERE id=?", (canonical(outcome), job_id))
        return outcome

    def saved(self, job_id, stage):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('SELECT request,status,response FROM steps WHERE job_id=? AND stage=?',
                             (job_id, stage)).fetchone()
        if row is None:
            return None
        if row[1] in ('retryable_rate_limit', 'retryable_not_dispatched'):
            return None
        if row[1] != 'completed':
            raise UnknownOutcomeError('A dispatched call has no durable completed response')
        return {'request': json.loads(row[0]), 'response': json.loads(row[2])}

    def checkpoint(self, job_id, stage, value):
        class Checkpoint:
            journal_identity = 'program-owned-checkpoint-v1'

            def request(self, payload):
                return payload
        return self.step(job_id, stage, value, Checkpoint())

    def finish(self, job_id, status, outcome):
        if status not in ('completed', 'rejected', 'deferred', 'uncertain', 'failed', 'conflict'):
            raise ValueError('Invalid final maintenance status')
        with closing(sqlite3.connect(self.path)) as db, db:
            changed = db.execute('UPDATE jobs SET status=?,outcome=?,owner=NULL WHERE id=? AND status=\'running\' AND owner=?',
                                 (status, canonical(outcome), job_id, self.owner)).rowcount
            if changed != 1:
                raise ValueError('Only the owning worker may finish a running job')

    def requeue(self, job_id, outcome):
        """Yield a durable window boundary without discarding completed calls."""
        if not isinstance(outcome, dict) or outcome.get('status') not in ('pending', 'window_pending', 'rate_limited'):
            raise ValueError('A yielded window needs an explicit pending outcome')
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute("SELECT 1 FROM steps WHERE job_id=? AND status='dispatched' LIMIT 1",
                          (job_id,)).fetchone():
                raise UnknownOutcomeError('Cannot requeue a dispatched call without a durable response')
            changed = db.execute("UPDATE jobs SET status='pending',outcome=?,owner=NULL "
                                 "WHERE id=? AND status='running' AND owner=?",
                                 (canonical(outcome), job_id, self.owner)).rowcount
            if changed != 1:
                raise ValueError('Only the owning worker may yield a running job')

    def status(self, job_id):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('SELECT status,outcome FROM jobs WHERE id=?', (job_id,)).fetchone()
        if row is None:
            raise KeyError(job_id)
        return {'status': row[0], 'outcome': None if row[1] is None else json.loads(row[1])}

    def counts(self):
        with closing(sqlite3.connect(self.path)) as db:
            counts = dict(db.execute('SELECT status,COUNT(*) FROM jobs GROUP BY status'))
            deferred = sum(len(json.loads(row[0]).get('deferred', ())) for row in db.execute(
                "SELECT outcome FROM jobs WHERE status='completed' AND outcome IS NOT NULL"))
            if deferred:
                counts['deferred_items'] = deferred
            return counts

    def event(self, job_id):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute('SELECT event FROM jobs WHERE id=?', (job_id,)).fetchone()
        if row is None:
            raise KeyError(job_id)
        event = AnswerRecord(row[0])
        if event.id != job_id:
            raise ValueError('Queue event digest mismatch')
        return event


class AnswerGrowthCoordinator:
    def __init__(self, event_store, l1_queue, association_queue):
        if l1_queue.lane != 'l1' or association_queue.lane != 'association':
            raise ValueError('Growth coordinator requires two separately named lanes')
        paths = [Path(item.path).resolve() for item in (event_store, l1_queue, association_queue)]
        if len(set(paths)) != 3:
            raise ValueError('Events and both maintenance queues must use separate files')
        self.event_store = event_store
        self.l1_queue, self.association_queue = l1_queue, association_queue

    def submit(self, event):
        self.event_store.record(event)
        result = {'event_id': event.id, 'lanes': {}}
        for lane, queue in (('l1', self.l1_queue), ('association', self.association_queue)):
            try:
                queue.submit(event)
                result['lanes'][lane] = 'queued'
            except Exception as error:
                result['lanes'][lane] = {'status': 'fanout_pending', 'error_type': type(error).__name__}
        return result

    def reconcile(self, *, limit=100):
        if type(limit) is not int or limit < 1:
            raise ValueError('Reconciliation limit must be positive')
        results = []
        for event in self.event_store.events():
            if len(results) == limit:
                break
            missing = False
            for queue in (self.l1_queue, self.association_queue):
                try:
                    queue.status(event.id)
                except KeyError:
                    missing = True
            if missing:
                results.append(self.submit(event))
        return results


def _model_binding(model):
    from .model_journal import model_identity
    binding, current, seen = {}, model, set()
    while id(current) not in seen:
        seen.add(id(current))
        budget = getattr(current, 'token_budget', getattr(current, 'budget', None))
        tokenizer = getattr(current, 'tokenizer', None)
        if budget is not None:
            binding['token_budget'] = asdict(budget)
        if tokenizer is not None:
            binding['tokenizer'] = {'model': tokenizer.model, 'name': tokenizer.name,
                                    'framing_tokens': tokenizer.framing_tokens}
        if hasattr(current, '_config') and hasattr(current, 'purpose'):
            binding['identity'] = model_identity(current)
            return binding
        if hasattr(current, 'journal_identity'):
            binding['identity'] = current.journal_identity
            canonical(binding)
            return binding
        next_model = getattr(current, 'backend', getattr(current, 'model', None))
        if next_model is None:
            break
        current = next_model
    raise ValueError('An injected growth model requires an explicit journal_identity')
