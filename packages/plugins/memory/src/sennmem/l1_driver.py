"""P5 commit driver: propose -> compile -> review -> apply over the planned windows.

Waves. Windows run in plan order. The first ``warmup`` windows are waves of
one, then waves of ``wave_size``. Every window of a wave is proposed against
the same L1 version (the wave base). The reuse index is updated for that base
and all of the wave's proposal requests are built and stored before any
dispatch, so a resumed wave sends byte-identical requests.

Single writer. The coordinating thread commits windows in plan order.
``apply_review`` recompiles each reviewed proposal against the current L1, so
links an earlier window of the same wave already committed are skipped, not
duplicated. Every commit is one additive plan in a hash-chained log; the L1
document is the seed plus the replayed log, validated as a whole.

Journal. Each model step (``propose``, ``review-NNN``) has one row. A
completed reply is reused exactly, also when it later fails validation. A
step proved rate limited or never dispatched may be dispatched again with the
same request. A step left ``dispatched`` (crash) or ``failed`` (any other
transport outcome) blocks the run until someone decides how to recover it;
nothing here replays it.

Failures. Invalid output fails only its window and is never rerolled: the
transport's schema failure after its own retries, compile, reference and
coverage errors in a proposal, and inconsistent verdicts. The raw reply stays
in the journal. The run stops when failed windows exceed ``failure_share`` of
all windows, after ``consecutive_failures`` failed windows in a row, on any
unknown transport outcome or program error, or when a throttled step was
requeued ``rate_requeues`` times. Rejections and coverage gaps are normal
results.

Admission. One ``AdaptiveDispatch`` scope for the run: it starts at
``initial`` wire calls, never exceeds ``maximum``, halves on a proved service
throttle and honours Retry-After, and adds one after each
``growth_successes`` consecutive successes. Reviews are served before new
proposals. An optional bucket caps estimated input tokens per minute.

Events. ``l1.run.*``, ``l1.wave.*`` and ``l1.window.*`` go to the
``tei_memory.log`` runtime logger with running window totals; every
``HEARTBEAT_SECONDS`` a heartbeat adds the admission snapshot. They carry
counts and identifiers only, never source text or replies.

Recovery. ``DriverState`` reads a run without its inputs. Each blocked step
gets one explicit, logged decision: ``adopt`` the reply the transport saved
for that dispatch, only after it is proved to answer the exact journaled
request; ``resend`` the same request as a new dispatch, which needs
``accept_duplicate`` unless the transport provably never started an attempt;
or ``abandon`` the window, which then counts as failed. A run and a recovery
never share a state directory: both hold its lock.

This module calls no model by itself: the caller supplies the model adapters
(``StageModel`` for the configured Antigravity stages, fakes in tests).
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field
import fcntl
import hashlib
import inspect
import json
import logging
from pathlib import Path
import sqlite3
import threading
import time
from types import SimpleNamespace

from .answer_growth import (NotDispatchedOutcome, RateLimitedOutcome, UnknownOutcomeError, _not_dispatched_report,
                            _rate_limit_attempt, canonical, digest)
from . import l1_propose, l1_review
from .l1_propose import NameMatcher, candidate_ids
from .l1_reuse_index import INDEX_CONTRACT, POLICY, QUOTAS, build_node_index, seed_names

LEGACY_CONTRACT = 'sennmem-l1-commit-driver-v1'
CONTRACT = 'sennmem-l1-commit-driver-v2'
LEGACY_EXPORT_CONTRACT = 'sennmem-l1-commit-export-v1'
EXPORT_CONTRACT = 'sennmem-l1-commit-export-v2'
GROUNDING_EXPORT_CONTRACT = 'sennmem-l1-grounding-export-v1'
STAGES = {'propose': 'l1_batch_propose', 'review': 'l1_batch_review'}
RETRYABLE = ('planned', 'retryable_rate_limit', 'retryable_not_dispatched', 'retryable_recovery')
SETTLED = RETRYABLE + ('completed', 'invalid_output', 'abandoned')
DECISIONS = ('adopt', 'resend', 'abandon')
LOCK = 'driver.lock'
HEARTBEAT_SECONDS = 15.
SCHEMA = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE windows(ordinal INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, wave INTEGER NOT NULL,
                     status TEXT NOT NULL, outcome TEXT, candidates TEXT);
CREATE TABLE waves(number INTEGER PRIMARY KEY, base_seq INTEGER NOT NULL, base_sha256 TEXT NOT NULL,
                   index_binding TEXT NOT NULL, planned_at REAL NOT NULL);
CREATE TABLE steps(window TEXT NOT NULL, stage TEXT NOT NULL, request_sha256 TEXT NOT NULL, request TEXT NOT NULL,
                   status TEXT NOT NULL, dispatches INTEGER NOT NULL, response TEXT, report TEXT, error TEXT,
                   PRIMARY KEY(window, stage));
CREATE TABLE commits(seq INTEGER PRIMARY KEY, window TEXT NOT NULL UNIQUE, plan TEXT NOT NULL, result TEXT NOT NULL,
                     chain_sha256 TEXT NOT NULL);
CREATE TABLE vectors(sha256 TEXT PRIMARY KEY, text TEXT NOT NULL, vector BLOB NOT NULL);
CREATE TABLE invocations(number INTEGER PRIMARY KEY, started REAL NOT NULL, finished REAL, limits TEXT NOT NULL,
                         summary TEXT);
CREATE TABLE recoveries(number INTEGER PRIMARY KEY, created REAL NOT NULL, window TEXT NOT NULL, stage TEXT NOT NULL,
                        decision TEXT NOT NULL, record TEXT NOT NULL);
"""


@dataclass(frozen=True)
class DriverSettings:
    """Bound into the run: each of these changes the requests, so a resume under others is refused."""
    wave_size: int = 16
    warmup: int = 20
    review_limit: int = l1_review.MAX_ITEMS
    quotas: tuple = tuple(QUOTAS.items())
    construction_profile: str = 'research'

    def __post_init__(self):
        if any(type(value) is not int or value < low for value, low in
               ((self.wave_size, 1), (self.warmup, 0), (self.review_limit, 1))):
            raise ValueError('Driver wave_size and review_limit must be positive, warmup nonnegative')
        if not all(isinstance(name, str) and type(value) is int and value >= 0 for name, value in self.quotas):
            raise ValueError('Driver quotas must be (category, nonnegative count) pairs')
        if self.construction_profile not in ('research', 'simple'):
            raise ValueError('Driver construction_profile must be research or simple')
        if self.construction_profile == 'simple' and self.review_limit > 48:
            raise ValueError('The simple construction profile reviews at most 48 items in one call')


def _construction_apis(profile):
    """Bind one construction contract to this driver, without changing module globals."""
    if profile == 'research':
        return l1_propose, l1_review
    from . import l1_simple

    return (SimpleNamespace(CONTRACT=l1_simple.PROPOSE_CONTRACT, PROMPT=l1_simple.PROPOSE_PROMPT,
                            SIGNATURE=l1_simple.PROPOSE_SIGNATURE, build_request=l1_simple.build_request,
                            request_digest=l1_simple.request_digest, compile_reply=l1_simple.compile_reply,
                            tier0_findings=l1_simple.tier0_findings, reply_schema=l1_simple.reply_schema,
                            schema_fingerprints=l1_simple.schema_fingerprints),
            SimpleNamespace(CONTRACT=l1_simple.REVIEW_CONTRACT, PROMPT=l1_simple.REVIEW_PROMPT,
                            SIGNATURE=l1_simple.REVIEW_SIGNATURE, review_parts=l1_simple.review_parts,
                            build_review_request=l1_simple.build_review_request,
                            apply_review=l1_simple.apply_review, review_schema=l1_simple.review_schema))


@dataclass(frozen=True)
class RunLimits:
    """Per invocation and never bound, so a stopped run may resume under explicitly changed limits."""
    maximum: int = 16
    initial: int = 4
    growth_successes: int = 4
    cooldown: float = 60.
    start_interval: float = .5
    queue_timeout: float = 6 * 3600.
    workers: int | None = None
    failure_share: float = .02
    consecutive_failures: int = 5
    rate_requeues: int = 2
    tokens_per_minute: int | None = None
    max_waves: int | None = None
    stop_file: str | None = None

    def __post_init__(self):
        if not 0 <= self.failure_share <= 1 or type(self.consecutive_failures) is not int \
                or self.consecutive_failures < 1 or type(self.rate_requeues) is not int or self.rate_requeues < 0:
            raise ValueError('Run failure_share must be in [0, 1], consecutive_failures positive, '
                             'rate_requeues nonnegative')
        for name in ('workers', 'tokens_per_minute', 'max_waves'):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or value < 1):
                raise ValueError(f'Run {name} must be a positive integer or None')


@dataclass
class DriverInputs:
    """Everything the run reads; nothing here is written."""
    records: object
    windows: list
    windows_sha256: str
    release_manifest_sha256: str
    seed_document: dict
    entities: dict
    seed_index: object
    queries: object
    targets: object
    sources: dict = field(default_factory=dict)


def plan_waves(count, *, warmup, wave_size):
    """Window ordinals per wave: ``warmup`` single windows, then chunks of ``wave_size``."""
    head = [[ordinal] for ordinal in range(min(warmup, count))]
    rest = list(range(len(head), count))
    return head + [rest[start:start + wave_size] for start in range(0, len(rest), wave_size)]


class TokenRate:
    """Input-token bucket refilled at ``per_minute``; a request larger than it waits for a full bucket."""

    def __init__(self, per_minute, *, clock=time.monotonic):
        self.capacity, self.clock = float(per_minute), clock
        self.tokens, self.stamp = self.capacity, clock()
        self.lock = threading.Lock()

    def take(self, amount, stop):
        """Wait until ``amount`` may be spent; False if ``stop`` was set first."""
        while True:
            with self.lock:
                now = self.clock()
                self.tokens = min(self.capacity, self.tokens + (now - self.stamp) * self.capacity / 60)
                self.stamp = now
                need = min(float(amount), self.capacity)
                if self.tokens >= need:
                    self.tokens -= amount
                    return True
                wait = (need - self.tokens) * 60 / self.capacity
            if stop.wait(min(wait, 1.)):
                return False


class StageModel:
    """A configured Antigravity stage; returns the transport report. Keys never enter its identity."""

    def __init__(self, model_config, stage):
        if stage not in STAGES.values():
            raise ValueError(f'Unknown L1 driver stage {stage}')
        purpose = model_config['stages'][stage]['purpose']
        settings = model_config['purposes'][purpose]
        if not settings['enabled']:
            raise ValueError(f'Model purpose {purpose} is not enabled')
        provider = next(row for row in model_config['provider'] if row['name'] == settings['provider'])
        if provider['type'] != 'antigravity_cli':
            raise ValueError(f'Stage {stage} needs an Antigravity CLI provider to send its output signature')
        from packages.plugins.memory.src.tei_memory.antigravity_cli import ANTIGRAVITY_ARGV_VARIANT, TIMEOUT_POLICY
        self.config, self.stage = model_config, stage
        self.identity = {'stage': stage, 'purpose': purpose, 'provider': provider['name'],
                         'provider_type': provider['type'], 'model': settings['model'],
                         'reasoning': settings['reasoning'], 'timeout': settings['timeout'],
                         'transport': {'argv_variant': ANTIGRAVITY_ARGV_VARIANT,
                                       'timeout_policy': TIMEOUT_POLICY}}

    def __call__(self, request, workdir):
        from packages.plugins.memory.src.tei_memory.model_config import run_stage

        return run_stage(stage=self.stage, model_config=self.config, workdir=workdir,
                         system_prompt=request['prompt'], data=request['data'], schema=request['schema'],
                         output_signature=request['output_signature'])


class _InvalidOutput(Exception):
    def __init__(self, stage, detail):
        self.stage, self.detail = stage, detail
        super().__init__(f'{stage}: {detail}')


class _NotStarted(Exception):
    pass


class _RateLimited(Exception):
    pass


class _Unknown(Exception):
    pass


def _never_dispatched(report):
    """True when no attempt produced anything but a proved throttle and the last never reached the wire."""
    if _not_dispatched_report(report):
        return True
    return (isinstance(report, dict) and report.get('success') is not True and report.get('output') is None
            and (report.get('cancelled_before_dispatch') is True or report.get('failed_before_dispatch') is True)
            and isinstance(report.get('attempts'), list)
            and all(isinstance(row, dict) and row.get('rate_limited') is True and row.get('output') is None
                    for row in report['attempts']))


def _classify(report):
    if _rate_limit_attempt(report) is not None:
        return 'retryable_rate_limit'
    if _never_dispatched(report):
        return 'retryable_not_dispatched'
    if isinstance(report, dict) and report.get('error_kind') == 'invalid_output' and report.get('output') is None:
        return 'invalid_output'
    return 'failed'


def _report_summary(report):
    if not isinstance(report, dict):
        return None
    keys = ('error_kind', 'success', 'model', 'elapsed_seconds', 'usage', 'report_path',
            'cancelled_before_dispatch', 'failed_before_dispatch')
    summary = {key: report[key] for key in keys if key in report}
    summary['attempts'] = [{key: row.get(key) for key in ('error_kind', 'transient', 'rate_limited', 'returncode',
                                                          'exit_forced_after_result')}
                           for row in report.get('attempts', ()) if isinstance(row, dict)]
    return summary


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def extend_document(document, plans, targets):
    """``document`` plus additive commit plans, validated as a whole."""
    from .maintenance import L1_TABLES, _navigation

    rows = {table: list(document[table]) for table in L1_TABLES}
    changed = False
    for plan in plans:
        for operation in plan['operations']:
            if (operation['operation'] != 'add' or operation['source_ids'] or operation['remove_edge_ids']
                    or operation['remove_hardlink_ids']):
                raise ValueError('The commit driver only applies additive plans')
            rows['index_nodes'] += operation['nodes']
            rows['exploration_edges'] += operation['edges']
            rows['hardlinks'] += operation['hardlinks']
            changed = True
    return _navigation(rows, targets) if changed else document


def chained_plans(rows, genesis, *, bind_result=False):
    """Check the ordered commit chain; v2 also binds the complete review/grounding result.

    Legacy read-only reports explicitly use the four-column v1 chain. A v2
    caller must supply a fifth column containing the stored result JSON.
    """
    previous, plans = genesis, []
    for row in rows:
        if len(row) != (5 if bind_result else 4):
            raise ValueError('Commit chain columns do not match its contract')
        seq, window, plan, chain = row[:4]
        plan = json.loads(plan)
        payload = {'previous': previous, 'seq': seq, 'window': window, 'plan': plan}
        if bind_result:
            payload['result'] = json.loads(row[4])
        if seq != len(plans) + 1 or chain != digest(payload):
            raise ValueError('The commit log does not match its hash chain')
        plans.append(plan)
        previous = chain
    return plans, previous


def _grounding_counts(grounding):
    """Source-side counts remain separate from the legacy Episode link-touch metric."""
    if grounding.get('contract') in {'sennmem-l1-simple-grounding-v1', 'sennmem-l1-simple-grounding-v2'}:
        return {'source_record_occurrences': len(grounding['source_records']),
                'reviewed_item_occurrences': len(grounding['items']),
                'retained_item_occurrences': sum(row['status'] == 'approved' for row in grounding['items'])}
    return {'source_units': len(grounding['source_units']),
            'independently_reviewed_units': len(grounding['reviewed_coverage']),
            'negative_source_reviews': sum(not row['approved'] for row in grounding['reviewed_coverage']),
            'missing_facets': sum(len(row['missing_facets']) for row in grounding['reviewed_coverage']),
            'deferred_facets': sum(facet['status'] == 'deferred' for row in grounding['source_coverage']
                                   for facet in row['facets']),
            'source_coverage_gaps': len(grounding['coverage_gaps'])}


class _Store:
    """The run's SQLite state, its lock and its summary; none of this needs the run inputs."""

    def _connect(self):
        return closing(sqlite3.connect(self.path, timeout=60, isolation_level=None))

    @contextmanager
    def _write(self):
        with self._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            try:
                yield db
            except BaseException:
                db.execute('ROLLBACK')
                raise
            db.execute('COMMIT')

    def _read(self, sql, parameters=()):
        with self._connect() as db:
            return db.execute(sql, parameters).fetchall()

    @contextmanager
    def _exclusive(self):
        with (self.root / LOCK).open('a') as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise RuntimeError('Another driver process holds this state directory') from error
            yield

    def blocked(self):
        """Steps whose transport outcome is unknown: left dispatched by a crash, or failed in transport."""
        return [{'window': window, 'stage': stage, 'status': status, 'dispatches': dispatches, 'error': error}
                for window, stage, status, dispatches, error in self._read(
                    f"SELECT window, stage, status, dispatches, error FROM steps WHERE status NOT IN "
                    f"({','.join('?' * len(SETTLED))}) ORDER BY window, stage", SETTLED)]

    def summary(self):
        windows, failures, totals, coverage = {}, {}, {}, {'covered': 0, 'coverage_gap': 0, 'uncovered': 0}
        for status, outcome in self._read('SELECT status, outcome FROM windows'):
            windows[status] = windows.get(status, 0) + 1
            if status == 'failed':
                kind = json.loads(outcome)['kind']
                failures[kind] = failures.get(kind, 0) + 1
        added = {'nodes': 0, 'hardlinks': 0, 'edges': 0}
        source_coverage = {'windows_with_ledger': 0, 'windows_without_ledger': 0,
                           'semantic_accuracy': 'not_measured', 'semantic_completeness_assessed': False}
        findings, warnings = {}, 0
        for plan, result in self._read('SELECT plan, result FROM commits'):
            plan, result = json.loads(plan), json.loads(result)
            grounding = result.get('grounding')
            if grounding is None:
                source_coverage['windows_without_ledger'] += 1
            else:
                source_coverage['windows_with_ledger'] += 1
                for key, value in _grounding_counts(grounding).items():
                    source_coverage[key] = source_coverage.get(key, 0) + value
            for key, value in result['counts'].items():
                totals[key] = totals.get(key, 0) + value
            for operation in plan['operations']:
                for key in added:
                    added[key] += len(operation[key])
            coverage['covered'] += len(result['coverage']['covered'])
            coverage['coverage_gap'] += len(result['coverage']['coverage_gap'])
            coverage['uncovered'] += len(result['coverage']['uncovered'])
            warnings += len(result['warnings'])
            for row in result['findings']:
                findings[row['code']] = findings.get(row['code'], 0) + 1
        steps, usage, dispatches = {}, {}, 0
        for stage, status, count, report in self._read('SELECT stage, status, dispatches, report FROM steps'):
            key = f'{"review" if stage.startswith("review") else stage}.{status}'
            steps[key] = steps.get(key, 0) + 1
            dispatches += count
            report = json.loads(report) if report else None
            for name, value in ((report or {}).get('usage') or {}).items():
                if isinstance(value, (int, float)):
                    usage[name] = usage.get(name, 0) + value
        commits = self._read('SELECT COUNT(*) FROM commits')[0][0]
        return {'windows': windows, 'failures': failures, 'items': totals, 'added': added, 'episodes': coverage,
                'episode_coverage_meaning': 'Episode link coverage only; not source-facet completeness.',
                'source_coverage': source_coverage,
                'warnings': warnings, 'findings': findings, 'steps': steps, 'dispatches': dispatches,
                'usage': usage, 'commits': commits}


class CommitDriver(_Store):
    def __init__(self, state_dir, inputs, models, *, settings=DriverSettings(), embedder=None):
        self.root = Path(state_dir).absolute()
        # The transport queues a call as a review when any path part says so.
        if any('review' in part for part in self.root.parts):
            raise ValueError('The driver state path must not contain "review"; it would mark proposals as reviews')
        self.inputs, self.models, self.settings, self.embedder = inputs, models, settings, embedder
        self.proposal_api, self.review_api = _construction_apis(settings.construction_profile)
        self._check_inputs()
        self.windows = inputs.windows
        self.waves = plan_waves(len(self.windows), warmup=settings.warmup, wave_size=settings.wave_size)
        self.wave_of = {ordinal: number for number, ordinals in enumerate(self.waves) for ordinal in ordinals}
        self.names = seed_names(inputs.entities)
        self.person_names = {row['node_id']: list(row['identity_terms']) for row in inputs.entities['people']}
        self.matcher = NameMatcher(self.person_names)
        self.binding = self._binding()
        self.path = self.root / 'driver.sqlite'
        self._initialize()
        self._stop, self._reason, self._lock = threading.Event(), None, threading.Lock()
        self._controller = self._bucket = self._limits = None
        self._settled = {'committed': 0, 'failed': 0}

    # Inputs and binding -------------------------------------------------------------------------------------

    def _check_inputs(self):
        from .maintenance import _navigation

        inputs = self.inputs
        index, queries = inputs.seed_index.binding, inputs.queries.binding
        if index.get('policy') != POLICY or index['document_sha256'] != digest(inputs.seed_document):
            raise ValueError('The seed reuse index was not built from this seed document under the current policy')
        if index['source'].get('release_manifest_sha256') != inputs.release_manifest_sha256:
            raise ValueError('The seed reuse index belongs to a different release')
        if (queries['windows_sha256'] != inputs.windows_sha256
                or queries.get('release_manifest_sha256', inputs.release_manifest_sha256)
                != inputs.release_manifest_sha256):
            raise ValueError('The window queries belong to a different window plan or release')
        if queries['embedding'] != index['embedding']:
            raise ValueError('Window queries and the reuse index use different embedding models')
        if [window['ordinal'] for window in inputs.windows] != list(range(len(inputs.windows))):
            raise ValueError('Windows must be in plan order')
        self.seed = _navigation(inputs.seed_document, inputs.targets)
        if digest(self.seed) != digest(inputs.seed_document):
            raise ValueError('The seed document is not in canonical validated form')
        if set(self.models) != set(STAGES) or any(not isinstance(model.identity, dict)
                                                  for model in self.models.values()):
            raise ValueError('The driver needs propose and review models with an explicit identity')

    def _binding(self):
        index = self.inputs.seed_index.binding
        proposal, review = self.proposal_api, self.review_api
        texts = {'propose_prompt': proposal.PROMPT, 'propose_signature': proposal.SIGNATURE,
                 'review_prompt': review.PROMPT, 'review_signature': review.SIGNATURE,
                 'propose_schema_builder': inspect.getsource(proposal.reply_schema),
                 'review_schema_builder': inspect.getsource(review.review_schema)}
        schema_fingerprints = proposal.schema_fingerprints() if hasattr(proposal, 'schema_fingerprints') else {}
        return {'contract': CONTRACT, 'release_manifest_sha256': self.inputs.release_manifest_sha256,
                'windows_sha256': self.inputs.windows_sha256, 'windows': len(self.windows),
                'seed_document_sha256': digest(self.seed),
                'index': {'contract': INDEX_CONTRACT, 'policy': POLICY, 'embedding': index['embedding'],
                          'source': index['source']},
                'names_sha256': digest(self.names), 'person_names_sha256': digest(self.person_names),
                'contracts': {'propose': proposal.CONTRACT, 'review': review.CONTRACT,
                              'schema_fingerprints': schema_fingerprints,
                              **{key: _sha(value) for key, value in texts.items()}},
                'models': {key: model.identity for key, model in sorted(self.models.items())},
                'settings': asdict(self.settings), 'sources': self.inputs.sources}

    # Storage -----------------------------------------------------------------------------------------------

    def _initialize(self):
        expected = canonical(self.binding)
        if self.path.exists():
            stored = dict(self._read('SELECT key, value FROM meta'))
            if stored.get('binding') != expected:
                raise ValueError('Driver state was created for different inputs, models or settings; '
                                 'start a new run directory')
            return
        self.root.mkdir(parents=True, exist_ok=True)
        if any(self.root.iterdir()):
            raise ValueError('A new driver state directory must be empty')
        stage = self.root / '.driver.sqlite.new'
        with closing(sqlite3.connect(stage, isolation_level=None)) as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript(SCHEMA)
            db.execute('BEGIN')
            db.execute("INSERT INTO meta VALUES ('binding', ?)", (expected,))
            db.execute("INSERT INTO meta VALUES ('genesis', ?)", (digest({'contract': CONTRACT,
                                                                           'binding': self.binding}),))
            db.executemany("INSERT INTO windows VALUES (?, ?, ?, 'pending', NULL, NULL)",
                           [(window['ordinal'], window['id'], self.wave_of[window['ordinal']])
                            for window in self.windows])
            db.execute('COMMIT')
        stage.rename(self.path)

    # Document --------------------------------------------------------------------------------------------

    def _extend(self, document, plans):
        return extend_document(document, plans, self.inputs.targets)

    def _commits(self):
        """Committed plans in order, after checking the hash chain."""
        return chained_plans(self._read('SELECT seq, window, plan, chain_sha256, result FROM commits ORDER BY seq'),
                             dict(self._read('SELECT key, value FROM meta'))['genesis'], bind_result=True)

    def document(self):
        """The current L1: the seed plus every committed plan."""
        plans, _ = self._commits()
        return self._extend(self.seed, plans)

    # Run -------------------------------------------------------------------------------------------------

    def request_stop(self, reason):
        from packages.plugins.memory.src.tei_memory.log import event

        with self._lock:
            first = self._reason is None
            if first:
                self._reason = reason
        self._stop.set()
        if first:
            event('l1.run.stopping', reason=reason)
        if self._controller is not None:
            self._controller.close()

    def _stopping(self):
        if not self._stop.is_set() and self._limits.stop_file and Path(self._limits.stop_file).exists():
            self.request_stop('stop_requested')
        return self._stop.is_set()

    def run(self, limits=RunLimits()):
        """Process waves until done or stopped; returns the run summary."""
        with self._exclusive():
            return self._run(limits)

    def _run(self, limits):
        from packages.plugins.memory.src.tei_memory.log import event
        from packages.plugins.memory.src.tei_memory.model_dispatch import AdaptiveDispatch, use_dispatch

        self._stop.clear()
        self._reason, self._limits = None, limits
        self._bucket = TokenRate(limits.tokens_per_minute) if limits.tokens_per_minute else None
        with self._write() as db:
            invocation = db.execute('INSERT INTO invocations(started, limits) VALUES (?, ?)',
                                    (time.time(), canonical(asdict(limits)))).lastrowid
        if blocked := self.blocked():
            self._finish(invocation, {'status': 'stopped', 'reason': 'unknown_outcome', 'blocked_steps': blocked})
            event('l1.run.end', level=logging.ERROR, status='stopped', reason='unknown_outcome',
                  blocked_steps=len(blocked))
            raise UnknownOutcomeError(f'{len(blocked)} model steps have no recorded outcome or failed in transport; '
                                      'they need an explicit recovery decision before this run can continue '
                                      '(sennmem l1-driver inspect, then recover)')
        plans, _ = self._commits()
        self._document, self._seq = self._extend(self.seed, plans), len(plans)
        controller = AdaptiveDispatch(limits.maximum, initial=limits.initial, start_interval=limits.start_interval,
                                      cooldown=limits.cooldown, growth_successes=limits.growth_successes,
                                      growth_step=1, recovery_mode='gradual', queue_timeout=limits.queue_timeout,
                                      emit=lambda name, **fields: event(name, **fields))
        self._controller = controller
        waves_run = 0
        counts = dict(self._read('SELECT status, COUNT(*) FROM windows GROUP BY status'))
        self._settled = {key: counts.get(key, 0) for key in ('committed', 'failed')}
        event('l1.run.start', invocation=invocation, waves=len(self.waves), initial=limits.initial,
              maximum=limits.maximum, max_waves=limits.max_waves, **self._progress())
        if reason := self._threshold():
            self.request_stop(reason)
        pool = ThreadPoolExecutor(limits.workers or self.settings.wave_size, thread_name_prefix='l1-driver')
        beating = threading.Event()
        heartbeat = threading.Thread(target=self._heartbeat, args=(controller, beating), daemon=True,
                                     name='l1-driver-heartbeat')
        heartbeat.start()
        try:
            with use_dispatch(controller):
                for number, ordinals in enumerate(self.waves):
                    if self._stopping():
                        break
                    status = dict(self._read('SELECT ordinal, status FROM windows WHERE wave=?', (number,)))
                    pending = [ordinal for ordinal in ordinals if status[ordinal] == 'pending']
                    if not pending:
                        continue
                    if limits.max_waves is not None and waves_run >= limits.max_waves:
                        self.request_stop('max_waves')
                        break
                    base, requests = self._wave(number, ordinals)
                    event('l1.wave.start', wave=number, waves=len(self.waves), windows=len(pending),
                          base_sha256=digest(base)[:16])
                    self._run_wave(pending, base, requests, pool)
                    waves_run += 1
        except BaseException:
            self.request_stop('interrupted')
            raise
        finally:
            pool.shutdown(wait=True)
            beating.set()
            heartbeat.join()
            self._controller = None
            summary = {'status': 'stopped' if self._reason else 'completed', 'reason': self._reason,
                       'waves_run': waves_run, 'dispatch': controller.snapshot(), **self.summary()}
            self._finish(invocation, summary)
            event('l1.run.end', status=summary['status'], reason=summary['reason'], waves_run=waves_run,
                  **self._progress())
        return summary

    def _progress(self):
        return {'committed_windows': self._settled['committed'], 'failed_windows': self._settled['failed'],
                'total_windows': len(self.windows)}

    def _heartbeat(self, controller, stopped):
        from packages.plugins.memory.src.tei_memory.log import event

        while not stopped.wait(HEARTBEAT_SECONDS):
            event('l1.run.heartbeat', model_dispatch=controller.snapshot(), **self._progress())

    def _finish(self, invocation, summary):
        with self._write() as db:
            db.execute('UPDATE invocations SET finished=?, summary=? WHERE number=?',
                       (time.time(), canonical(summary), invocation))

    def _wave(self, number, ordinals):
        """(base document, {window ID: proposal request}) of a wave, planning it when it is new."""
        rows = self._read('SELECT base_seq, base_sha256 FROM waves WHERE number=?', (number,))
        if not rows:
            if any(status == 'pending' for (status,) in self._read('SELECT status FROM windows WHERE wave<?',
                                                                   (number,))):
                raise ValueError('An earlier wave still has pending windows')
            return self._document, self._plan_wave(number, ordinals, self._document, self._seq)
        base_seq, base_sha = rows[0]
        base = self._document if base_seq == self._seq else self._extend(self.seed, self._commits()[0][:base_seq])
        if digest(base) != base_sha:
            raise ValueError('The replayed L1 differs from the stored wave base')
        requests = {}
        ids = [self.windows[ordinal]['id'] for ordinal in ordinals]
        for window, sha, text in self._read(
                f"SELECT window, request_sha256, request FROM steps WHERE stage='propose' AND window IN "
                f"({','.join('?' * len(ids))})", ids):
            request = json.loads(text)
            if (self.proposal_api.request_digest(request) != sha or request['request_sha256'] != sha
                    or request['base_sha256'] != base_sha):
                raise ValueError(f'The stored proposal request of {window} does not match its wave')
            requests[window] = request
        if set(requests) != set(ids):
            raise ValueError('A planned wave is missing stored proposal requests')
        return base, requests

    def _previous_index(self):
        """Seed index rows plus every text embedded by earlier waves, as ``build_node_index`` reuses them."""
        import numpy as np

        index = self.inputs.seed_index
        texts, vectors = [row['text'] for row in index.rows], [index.vectors]
        stored = self._read('SELECT text, vector FROM vectors ORDER BY sha256')
        if stored:
            texts += [text for text, _ in stored]
            vectors.append(np.stack([np.frombuffer(blob, dtype=np.float32) for _, blob in stored]))
        return SimpleNamespace(rows=[{'text': text} for text in texts], vectors=np.concatenate(vectors),
                               binding={'embedding': index.binding['embedding']})

    def _plan_wave(self, number, ordinals, document, base_seq):
        import numpy as np
        from packages.plugins.memory.src.tei_memory.log import event

        if self.embedder is None:
            raise ValueError('Planning a new wave needs the embedding client')
        client, identity = self.embedder
        if identity != self.inputs.seed_index.binding['embedding']:
            raise ValueError('The embedding client differs from the reuse index embedding model')
        previous = self._previous_index()
        known = {_sha(row['text']) for row in previous.rows}
        index = build_node_index(document, self.names, client, previous=previous,
                                 binding={'source': self.inputs.seed_index.binding['source'], 'embedding': identity,
                                          'wave': number})
        new = {}
        for row, vector in zip(index.rows, index.vectors):
            key = _sha(row['text'])
            if key not in known:
                new[key] = (row['text'], np.asarray(vector, dtype=np.float32).tobytes())
        base_sha = digest(document)
        quotas = dict(self.settings.quotas)
        requests, candidates = {}, {}
        for ordinal in ordinals:
            window = self.windows[ordinal]
            queries, names = self.inputs.queries.for_window(window)
            result = index.candidates(queries, concept_ids=window['concepts'], episode_ids=window['episodes'],
                                      concept_names=names, quotas=quotas)
            requests[window['id']] = self.proposal_api.build_request(
                self.inputs.records, window, document, candidate_ids(result), base_sha256=base_sha)
            candidates[window['id']] = result
        with self._write() as db:
            db.executemany('INSERT OR IGNORE INTO vectors VALUES (?, ?, ?)',
                           [(key, text, blob) for key, (text, blob) in sorted(new.items())])
            db.execute('INSERT INTO waves VALUES (?, ?, ?, ?, ?)',
                       (number, base_seq, base_sha, canonical(index.binding), time.time()))
            for window, request in requests.items():
                db.execute("INSERT INTO steps VALUES (?, 'propose', ?, ?, 'planned', 0, NULL, NULL, NULL)",
                           (window, request['request_sha256'], canonical(request)))
                db.execute('UPDATE windows SET candidates=? WHERE id=?', (canonical(candidates[window]), window))
        event('l1.wave.planned', wave=number, windows=len(ordinals), nodes=index.binding['nodes'],
              embedded_texts=index.binding['embedded_texts'])
        return requests

    def _run_wave(self, ordinals, base, requests, pool):
        from packages.plugins.memory.src.tei_memory.log import event

        futures = [(self.windows[ordinal], pool.submit(self._work, self.windows[ordinal],
                                                       requests[self.windows[ordinal]['id']], base))
                   for ordinal in ordinals]
        # Ready windows commit in order up to the first one that did not settle; after a
        # threshold stop nothing more is committed. Uncommitted replies stay journaled.
        committing = True
        for window, future in futures:
            outcome = future.result()
            if not committing:
                continue
            if outcome['status'] == 'ready':
                try:
                    result = self.review_api.apply_review(
                        outcome['request'], outcome['reply'], outcome['reviews'], self._document)
                except ValueError as error:
                    self._fail(window, 'review_invalid', 'review', str(error))
                else:
                    self._commit(window, outcome, result)
                    event('l1.window.committed', window=window['id'], ordinal=window['ordinal'], **result['counts'],
                          **self._progress())
            elif outcome['status'] == 'invalid':
                self._fail(window, outcome['kind'], outcome['stage'], outcome['error'])
            else:
                self.request_stop(outcome['status'])
                committing = False
                continue
            if reason := self._threshold():
                self.request_stop(reason)
                committing = False

    def _work(self, window, request, base):
        """One window's model work against the wave base; returns an outcome and never raises an Exception."""
        identifier = window['id']
        try:
            try:
                reply = self._call(identifier, 'propose', request, self.models['propose'])
            except _InvalidOutput as error:
                return {'status': 'invalid', 'kind': 'proposal_transport_invalid', 'stage': 'propose',
                        'error': error.detail}
            try:
                compiled = self.proposal_api.compile_reply(request, reply, base)
                findings = self.proposal_api.tier0_findings(request, reply, compiled, base, self.matcher)
                parts = self.review_api.review_parts(reply, self.settings.review_limit)
                if self.settings.construction_profile == 'simple' and len(parts) != 1:
                    raise ValueError('The simple construction profile requires exactly one independent review')
                reviews = [self.review_api.build_review_request(request, reply, findings, part) for part in parts]
            except ValueError as error:
                return {'status': 'invalid', 'kind': 'proposal_invalid', 'stage': 'propose', 'error': str(error)}
            answers = []
            for number, review in enumerate(reviews, 1):
                stage = f'review-{number:03d}'
                try:
                    answers.append(self._call(identifier, stage, review, self.models['review']))
                except _InvalidOutput as error:
                    return {'status': 'invalid', 'kind': 'review_transport_invalid', 'stage': stage,
                            'error': error.detail}
            return {'status': 'ready', 'request': request, 'reply': reply, 'findings': findings,
                    'reviews': list(zip(reviews, answers))}
        except _NotStarted:
            return {'status': 'not_started'}
        except _RateLimited:
            self.request_stop('rate_limited')
            return {'status': 'rate_limited'}
        except _Unknown:
            self.request_stop('unknown_outcome')
            return {'status': 'unknown_outcome'}
        except Exception:
            self.request_stop('program_error')
            return {'status': 'program_error'}

    def _call(self, window, stage, request, model):
        for _ in range(self._limits.rate_requeues + 1):
            if self._stopping():
                raise _NotStarted
            if self._bucket is not None and not self._bucket.take(self._tokens(request), self._stop):
                raise _NotStarted
            try:
                return self._step(window, stage, request, model)
            except RateLimitedOutcome:
                continue
            except NotDispatchedOutcome:
                if not self._stop.is_set():
                    self.request_stop('not_dispatched')
                raise _NotStarted
            except _InvalidOutput:
                raise
            except Exception as error:
                raise _Unknown(stage) from error
        raise _RateLimited

    def _tokens(self, request):
        from .l1_propose import request_tokens
        from .token_budget import load_tokenizer

        if not hasattr(self, '_tokenizer'):
            self._tokenizer = load_tokenizer('l1-driver-rate', 'tiktoken:o200k_base')
        return request_tokens(request, self._tokenizer)

    def _step(self, window, stage, request, model):
        sha = request['request_sha256']
        with self._write() as db:
            row = db.execute('SELECT request_sha256, status, response, dispatches, error FROM steps '
                             'WHERE window=? AND stage=?', (window, stage)).fetchone()
            if row is None:
                db.execute("INSERT INTO steps VALUES (?, ?, ?, ?, 'planned', 0, NULL, NULL, NULL)",
                           (window, stage, sha, canonical(request)))
                dispatches = 0
            else:
                if row[0] != sha:
                    raise ValueError('A journaled model request changed; exact reuse is required')
                if row[1] == 'completed':
                    return json.loads(row[2])
                if row[1] == 'invalid_output':
                    raise _InvalidOutput(stage, row[4])
                if row[1] not in RETRYABLE:
                    raise UnknownOutcomeError('A dispatched or failed model call requires explicit recovery')
                dispatches = row[3]
            dispatches += 1
            db.execute("UPDATE steps SET status='dispatched', dispatches=? WHERE window=? AND stage=?",
                       (dispatches, window, stage))
        workdir = self.root / 'calls' / window / stage / f'dispatch-{dispatches:03d}'
        try:
            report = model(request, workdir)
            response = canonical(report['output'])
        except BaseException as error:
            report = getattr(error, 'report', None)
            status = _classify(report)
            detail = (report.get('error_kind') if isinstance(report, dict) else None) or type(error).__name__
            with self._write() as db:
                db.execute('UPDATE steps SET status=?, report=?, error=? WHERE window=? AND stage=?',
                           (status, canonical(_report_summary(report)), detail, window, stage))
            if status == 'retryable_rate_limit':
                raise RateLimitedOutcome(stage) from error
            if status == 'retryable_not_dispatched':
                raise NotDispatchedOutcome(stage) from error
            if status == 'invalid_output':
                raise _InvalidOutput(stage, detail) from error
            raise
        with self._write() as db:
            db.execute("UPDATE steps SET status='completed', response=?, report=?, error=NULL "
                       "WHERE window=? AND stage=?", (response, canonical(_report_summary(report)), window, stage))
        return json.loads(response)

    def _fail(self, window, kind, stage, error):
        from packages.plugins.memory.src.tei_memory.log import event

        outcome = {'status': 'failed', 'kind': kind, 'stage': stage, 'error': error}
        with self._write() as db:
            db.execute("UPDATE windows SET status='failed', outcome=? WHERE id=? AND status='pending'",
                       (canonical(outcome), window['id']))
        self._settled['failed'] += 1
        event('l1.window.failed', level=logging.WARNING, window=window['id'], ordinal=window['ordinal'], kind=kind,
              stage=stage, **self._progress())

    def _commit(self, window, outcome, result):
        plan = result['plan']
        document = self._extend(self._document, [plan])
        record = {key: result[key] for key in ('items', 'counts', 'warnings', 'coverage', 'present', 'grounding')}
        record.update(findings=outcome['findings'], proposal_request_sha256=outcome['request']['request_sha256'],
                      review_request_sha256=[review['request_sha256'] for review, _ in outcome['reviews']])
        added = {key: sum(len(operation[key]) for operation in plan['operations'])
                 for key in ('nodes', 'hardlinks', 'edges')}
        summary = {'status': 'committed', 'counts': result['counts'], 'added': added,
                   'coverage_gap': len(result['coverage']['coverage_gap']),
                   'uncovered': len(result['coverage']['uncovered']), 'warnings': len(result['warnings']),
                   'source_coverage': _grounding_counts(result['grounding'])}
        with self._write() as db:
            seq, previous = db.execute('SELECT seq, chain_sha256 FROM commits ORDER BY seq DESC LIMIT 1').fetchone() \
                or (0, db.execute("SELECT value FROM meta WHERE key='genesis'").fetchone()[0])
            summary['seq'] = seq + 1
            chain = digest({'previous': previous, 'seq': seq + 1, 'window': window['id'], 'plan': plan,
                            'result': record})
            db.execute('INSERT INTO commits VALUES (?, ?, ?, ?, ?)',
                       (seq + 1, window['id'], canonical(plan), canonical(record), chain))
            db.execute("UPDATE windows SET status='committed', outcome=? WHERE id=? AND status='pending'",
                       (canonical(summary), window['id']))
        self._document, self._seq = document, seq + 1
        self._settled['committed'] += 1

    def _threshold(self):
        statuses = [status for (status,) in self._read("SELECT status FROM windows WHERE status != 'pending' "
                                                       "ORDER BY ordinal")]
        failed, streak = statuses.count('failed'), 0
        for status in reversed(statuses):
            if status != 'failed':
                break
            streak += 1
        if failed > self._limits.failure_share * len(self.windows):
            return 'failure_share'
        if streak >= self._limits.consecutive_failures:
            return 'consecutive_failures'
        return None

    # Reporting -------------------------------------------------------------------------------------------

    def export(self, output):
        """Write the current L1 and the run's binding and summary into a new read-only artifact."""
        from .l1_windows import _json, write_artifact
        from .l1_quality import audit

        plans, head = self._commits()
        document = self._extend(self.seed, plans)
        grounding = {'contract': GROUNDING_EXPORT_CONTRACT,
                     'construction_profile': self.settings.construction_profile,
                     'source_version': self.inputs.release_manifest_sha256,
                     'document_sha256': digest(document),
                     'windows': [{'window': window, 'grounding': json.loads(result)['grounding']}
                                 for window, result in self._read('SELECT window, result FROM commits ORDER BY seq')],
                     'source_inventory': [{'target_kind': table[:-1], 'target_id': identifier,
                                           'record_sha256': record_hash}
                                          for table, hashes in self.inputs.records.hashes.items()
                                          for identifier, record_hash in hashes.items()],
                     'seed_legacy_links': [row['id'] for row in self.seed['hardlinks']]}
        quality = audit(document, grounding)
        meta = {'contract': EXPORT_CONTRACT, 'binding': self.binding, 'chain_sha256': head, 'commits': len(plans),
                'document_sha256': digest(document), 'summary': self.summary()}
        write_artifact(output, EXPORT_CONTRACT, {'document.json': _json(document), 'driver.json': _json(meta),
                                               'grounding.json': _json(grounding), 'quality.json': _json(quality)},
                       forbidden=(self.root,))
        return meta


def _transport_report(path):
    from packages.plugins.memory.src.tei_memory.codex_cli import _strict_json

    try:
        report = _strict_json(path.read_text(encoding='utf-8'))
    except (OSError, ValueError, UnicodeError):
        return None
    return report if isinstance(report, dict) else None


def _adoption_problem(request, identity, workdir, report, attempts):
    """None when the saved transport report answers exactly this request; otherwise why not."""
    from packages.plugins.memory.src.tei_memory.antigravity_cli import render_prompt
    from packages.plugins.memory.src.tei_memory.codex_cli import _OutputSchemaError, _validate

    if report is None:
        return 'the dispatch has no readable transport report'
    if report.get('success') is not True or 'output' not in report:
        return 'the transport report holds no successful reply'
    if report.get('workdir') != str(workdir.resolve()) or report.get('report_path') != str(
            (workdir / 'run_report.json').resolve()):
        return 'the transport report belongs to another directory'
    if report.get('model') != identity.get('model') or report.get('reasoning_effort') != identity.get('reasoning'):
        return 'the transport report names another model or reasoning effort'
    schema = json.dumps(request['schema'], ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    if report.get('schema_sha256') != _sha(schema) or report.get('output_signature_sha256') != _sha(
            request['output_signature']):
        return 'the transport report used another schema or output signature'
    rows = report.get('attempts')
    if (not isinstance(rows, list) or not rows or not isinstance(rows[-1], dict)
            or rows[-1].get('error_kind') is not None or rows[-1].get('output') != report['output']):
        return 'the last transport attempt did not produce the reported reply'
    if [path.name for path in attempts] != [f'attempt-{number:03d}' for number in range(1, len(rows) + 1)]:
        return 'the attempt directories do not match the transport report'
    prompt = render_prompt(request['prompt'], request['data'], request['schema'],
                           output_signature=request['output_signature'])
    for path in attempts:
        try:
            sent = (path / 'prompt.txt').read_text(encoding='utf-8')
        except (OSError, UnicodeError):
            sent = None
        if sent != prompt:
            return f'the prompt sent in {path.name} differs from the journaled request'
    try:
        _validate(report['output'], request['schema'], request['schema'])
    except (_OutputSchemaError, ValueError, TypeError):
        return 'the reply does not satisfy the request schema'
    return None


class DriverState(_Store):
    """An existing run read without its inputs: status, unknown-outcome evidence and explicit recovery."""

    def __init__(self, state_dir):
        self.root = Path(state_dir).absolute()
        self.path = self.root / 'driver.sqlite'
        if not self.path.is_file():
            raise ValueError(f'{self.root} holds no driver state')
        self.binding = json.loads(dict(self._read('SELECT key, value FROM meta'))['binding'])
        if self.binding.get('contract') not in {CONTRACT, LEGACY_CONTRACT}:
            raise ValueError('The state was written under another driver contract')

    def running(self):
        try:
            with self._exclusive():
                return False
        except RuntimeError:
            return True

    def status(self):
        last = self._read('SELECT number, started, finished, summary FROM invocations ORDER BY number DESC LIMIT 1')
        invocation = None
        if last:
            number, started, finished, summary = last[0]
            summary = json.loads(summary) if summary else {}
            invocation = {'number': number, 'started': started, 'finished': finished,
                          'status': summary.get('status'), 'reason': summary.get('reason')}
        binding = self.binding
        return {'state': str(self.root), 'running': self.running(), 'windows_planned': binding['windows'],
                'models': binding['models'], 'settings': binding['settings'], 'sources': binding['sources'],
                'last_invocation': invocation, 'blocked': self.blocked(),
                'recoveries': self._read('SELECT COUNT(*) FROM recoveries')[0][0], **self.summary()}

    def _evidence(self, window, stage):
        rows = self._read('SELECT status, dispatches, error, request FROM steps WHERE window=? AND stage=?',
                          (window, stage))
        if not rows:
            raise ValueError(f'No step {stage} of window {window}')
        status, dispatches, error, text = rows[0]
        request = json.loads(text)
        identity = self.binding['models']['review' if stage.startswith('review') else 'propose']
        workdir = self.root / 'calls' / window / stage / f'dispatch-{dispatches:03d}'
        attempts = sorted(path for path in workdir.glob('attempt-*') if path.is_dir()) if workdir.is_dir() else []
        report = _transport_report(workdir / 'run_report.json')
        evidence = {'window': window, 'stage': stage, 'status': status, 'dispatches': dispatches, 'error': error,
                    'request_sha256': request['request_sha256'], 'workdir': str(workdir),
                    'report': None if report is None else {
                        key: report.get(key) for key in ('success', 'error_kind', 'elapsed_seconds')},
                    'attempt_directories': len(attempts)}
        # Only this transport proves "no attempt directory" means no CLI process was started.
        if identity.get('provider_type') != 'antigravity_cli':
            evidence.update(wire='unknown', adoptable=False,
                            adopt_problem='the step was not sent through the Antigravity transport')
        else:
            problem = _adoption_problem(request, identity, workdir, report, attempts)
            evidence.update(wire='possible' if attempts else 'not_started', adoptable=problem is None,
                            adopt_problem=problem)
        return evidence, report

    def inspect(self):
        """Evidence for every blocked step; reading it changes nothing."""
        return [self._evidence(row['window'], row['stage'])[0] for row in self.blocked()]

    def recover(self, window, stage, decision, *, reason, accept_duplicate=False):
        """Apply one explicit decision to one blocked step and log it; never calls a model."""
        if decision not in DECISIONS:
            raise ValueError(f'Recovery decision must be one of {", ".join(DECISIONS)}')
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError('A recovery decision needs a written reason')
        with self._exclusive():
            evidence, report = self._evidence(window, stage)
            if evidence['status'] in SETTLED:
                raise ValueError(f'Step {stage} of window {window} is {evidence["status"]}, not blocked')
            if decision == 'adopt' and not evidence['adoptable']:
                raise ValueError(f'Cannot adopt the reply: {evidence["adopt_problem"]}')
            if decision == 'resend' and evidence['wire'] != 'not_started' and not accept_duplicate:
                raise ValueError('The earlier dispatch may have reached the model; resending needs accept_duplicate')
            record = {'decision': decision, 'reason': reason.strip(), 'accept_duplicate': bool(accept_duplicate),
                      'evidence': evidence}
            with self._write() as db:
                row = db.execute('SELECT status, dispatches FROM steps WHERE window=? AND stage=?',
                                 (window, stage)).fetchone()
                state = db.execute('SELECT status FROM windows WHERE id=?', (window,)).fetchone()
                if row != (evidence['status'], evidence['dispatches']) or state != ('pending',):
                    raise ValueError('The step or its window changed while it was being recovered')
                number = db.execute('INSERT INTO recoveries(created, window, stage, decision, record) '
                                    'VALUES (?, ?, ?, ?, ?)',
                                    (time.time(), window, stage, decision, canonical(record))).lastrowid
                if decision == 'adopt':
                    db.execute("UPDATE steps SET status='completed', response=?, report=?, error=NULL "
                               "WHERE window=? AND stage=?", (canonical(report['output']),
                                                             canonical(_report_summary(report)), window, stage))
                elif decision == 'resend':
                    db.execute("UPDATE steps SET status='retryable_recovery' WHERE window=? AND stage=?",
                               (window, stage))
                else:
                    db.execute("UPDATE steps SET status='abandoned' WHERE window=? AND stage=?", (window, stage))
                    outcome = {'status': 'failed', 'kind': 'abandoned_unknown_outcome', 'stage': stage,
                               'error': evidence['error'], 'recovery': number}
                    db.execute("UPDATE windows SET status='failed', outcome=? WHERE id=?", (canonical(outcome), window))
        return {'recovery': number, **record}

    def adopt_all(self, *, reason):
        """Adopt every blocked step whose saved reply is proved; the others stay blocked."""
        return [self.recover(row['window'], row['stage'], 'adopt', reason=reason)
                for row in self.inspect() if row['adoptable']]


def configured_driver(state_dir, paths, model_config, *, settings=DriverSettings(), embedder=None):
    """A driver over the P1/P2 artifacts and the configured Antigravity stages; constructing it calls nothing."""
    models = {key: StageModel(model_config, stage) for key, stage in STAGES.items()}
    return CommitDriver(state_dir, load_inputs(*paths), models, settings=settings, embedder=embedder)


def load_inputs(release, plan_dir, seed_dir, index_dir, queries_dir):
    """Hash-checked driver inputs from the P1/P2 artifacts; nothing is written."""
    from .l1_reuse_index import load_node_index, load_seed, load_window_queries
    from .l1_seed import _ReleaseTargets
    from .l1_windows import ReleaseRecords, load_window_plan, verified_release

    release, release_binding = verified_release(release)
    plan, windows = load_window_plan(plan_dir, release)
    document, entities, seed_binding = load_seed(seed_dir, release_binding['manifest_sha256'])
    index = load_node_index(index_dir)
    queries = load_window_queries(queries_dir)
    sources = {'release': str(release), 'plan': str(Path(plan_dir).resolve()), 'seed': seed_binding,
               'index': str(Path(index_dir).resolve()), 'queries': str(Path(queries_dir).resolve())}
    return DriverInputs(records=ReleaseRecords(release), windows=windows, windows_sha256=plan['windows_sha256'],
                        release_manifest_sha256=release_binding['manifest_sha256'], seed_document=document,
                        entities=entities, seed_index=index, queries=queries, targets=_ReleaseTargets(release),
                        sources=sources)
