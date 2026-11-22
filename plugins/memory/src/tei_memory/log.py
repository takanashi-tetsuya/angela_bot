"""Thread-safe operational events; source prose and transport diagnostics stay private."""
from contextlib import contextmanager
from contextvars import ContextVar
from collections import deque
import hashlib
import re
import logging
import json
import math
import uuid
import os
from pathlib import Path
import sys
import time
from threading import RLock

_context = ContextVar('tei_log_context', default={})
_logger = logging.getLogger('tei_memory.runtime')
_logger.setLevel(logging.INFO)
_logger.propagate = False
_session_lock = RLock()
_root_session_context = {}


def colorize(text):
    stage = text.split('] ', 1)[-1].split(' ', 1)[0]
    if ' ERROR ' in text or ' CRITICAL ' in text or stage.endswith('.failed'):
        color = '31'
    elif ' WARNING ' in text or 'retry' in stage or 'wait' in stage:
        color = '33'
    elif stage.endswith(('.completed', '.done', '.validated')):
        color = '32'
    elif 'phase=alias_review' in text or 'purpose=lightweight' in text:
        color = '35'
    elif 'phase=review' in text:
        color = '97'
    else:
        color = '36'
    return f'\033[{color}m{text}\033[0m'


def color_enabled(stream):
    if 'NO_COLOR' in os.environ:
        return False
    setting = os.environ.get('TEI_LOG_COLOR', 'auto').lower()
    if setting not in ('auto', 'always', 'never'):
        raise ValueError('TEI_LOG_COLOR must be auto, always or never')
    return setting == 'always' or (setting == 'auto' and stream.isatty())


class ColorFormatter(logging.Formatter):
    def format(self, record):
        return colorize(super().format(record))


class EventFormatter(logging.Formatter):
    def format(self, record):
        return json.dumps({'timestamp': self.formatTime(record), 'level': record.levelname,
                           'thread': record.threadName, 'event': getattr(record, 'event_name', 'message'),
                           'fields': getattr(record, 'event_fields', {})}, ensure_ascii=False, default=str)


def active_log_path():
    """Return the existing producer's primary text log, if one owns this process."""
    for handler in tuple(_logger.handlers):
        if isinstance(handler, logging.FileHandler) and not isinstance(handler.formatter, EventFormatter):
            return Path(handler.baseFilename)
    return None


@contextmanager
def logging_session(path):
    global _root_session_context
    with _session_lock:
        existing = active_log_path()
        if existing is None:
            formatter = logging.Formatter('%(asctime)s %(levelname)-7s [%(threadName)s] %(message)s')
            console = logging.StreamHandler(sys.stderr)
            console.setFormatter(ColorFormatter(formatter._fmt) if color_enabled(sys.stderr) else formatter)
            file_handler = logging.FileHandler(Path(path), encoding='utf-8')
            file_handler.setFormatter(formatter)
            structured = logging.FileHandler(str(path) + '.jsonl', encoding='utf-8')
            structured.setFormatter(EventFormatter())
            handlers = [console, file_handler, structured]
            for handler in handlers:
                _logger.addHandler(handler)
            root_fields = {'run_id': uuid.uuid4().hex, 'pid': os.getpid()}
            _root_session_context = root_fields
    if existing is not None:
        yield
        return
    try:
        with context(**root_fields):
            event('process.started')
            try:
                yield
            except BaseException as error:
                interrupted = isinstance(error, KeyboardInterrupt)
                event('process.stopped', level=logging.INFO if interrupted else logging.ERROR,
                      status='interrupted' if interrupted else 'error', error_type=type(error).__name__)
                raise
            else:
                event('process.stopped', status='exited')
    finally:
        with _session_lock:
            for handler in handlers:
                _logger.removeHandler(handler)
                handler.close()
            _root_session_context = {}


@contextmanager
def logging_session_if_needed(path):
    """Join the root producer session or create it; never duplicate lifecycle/logs."""
    with logging_session(path):
        yield active_log_path()


@contextmanager
def context(**fields):
    token = _context.set({**_context.get(), **fields})
    try:
        yield
    finally:
        _context.reset(token)


def event(event_name, *, level=logging.INFO, **fields):
    values = {**_root_session_context, **_context.get(), **fields}
    _logger.log(level, '%s %s', event_name, ' '.join(f'{key}={value!s}' for key, value in values.items()),
                extra={'event_name': event_name, 'event_fields': values})


@contextmanager
def operation(stage, **fields):
    started = time.monotonic()
    with context(**fields):
        event(stage + '.start')
        try:
            yield
        except Exception as error:
            event(stage + '.failed', level=logging.ERROR, error_type=type(error).__name__,
                  elapsed_seconds=round(time.monotonic() - started, 2))
            raise
        else:
            event(stage + '.done', elapsed_seconds=round(time.monotonic() - started, 2))


def source_text_enabled(env_path=None):
    value = os.environ.get('TEI_LOG_SOURCE_TEXT')
    if value is None:
        path = Path(env_path) if env_path is not None else Path(__file__).resolve().parents[2] / '.env'
        if path.is_file():
            for line in path.read_text(encoding='utf-8').splitlines():
                key, separator, setting = line.strip().partition('=')
                if separator and key.strip() == 'TEI_LOG_SOURCE_TEXT':
                    value = setting.strip().strip('\"\'')
    if value is None:
        return False
    if value.lower() not in ('true', 'false', '1', '0'):
        raise ValueError('TEI_LOG_SOURCE_TEXT must be true/false or 1/0')
    return value.lower() in ('true', '1')


def source_event(text, **fields):
    if source_text_enabled():
        event('source.text', source_text=repr(text), **fields)


def progress_text(state, total=None):
    completed = state.get('completed', 0)
    failed = state.get('failed', 0)
    skipped = state.get('skipped', 0)
    warnings = state.get('warnings', 0)
    settled = completed + failed + skipped + warnings
    if total:
        ratio = min(1, settled / total)
        filled = int(20 * ratio)
        bar = '[' + '#' * filled + '-' * (20 - filled) + ']'
        progress = f'{bar} {settled}/{total} {ratio:.1%}'
    else:
        progress = f'processed={settled} total=?'
    status = state.get('status', '')
    return (f'{status + " " if status else ""}{progress} OK={completed} FAIL={failed} SKIP={skipped} '
            f'WARN={warnings} ACTIVE={state.get("in_flight", 0)}')



EVENTS = frozenset('''process.started process.stopped memory.build_heartbeat
memory.build_resources memory.build_dispatch memory.build_completed
memory.source_union.start memory.source_union.completed memory.prepare memory.index_model
memory.index_review_warnings memory.action_preflight memory.action_scheduler
memory.action_batch_committed memory.action_dispatch_stopped memory.relation_scheduler
memory.build_preparation_failed
memory.relation_workers_completed memory.relation_preflight memory.relation_wave_preflight
model.attempt.queued model.attempt.start model.attempt.done model.retry.wait model.dispatch_limit
model.dispatch_pacing l1.run.start l1.run.heartbeat l1.run.stopping l1.run.end l1.wave.start l1.wave.planned
l1.window.committed l1.window.failed
block.progress corpus.progress pipeline.start pipeline.started pipeline.stage pipeline.stop pipeline.stopped'''.split())
MAX_LINE = 64 * 1024
POLL_BYTES = 1024 * 1024


def token(value, fallback='unknown'):
    return value if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,96}', value) else fallback


def number(value, fallback=None):
    return value if type(value) is int and 0 <= value <= 10**12 else fallback


class ProgressView:
    """One incremental operational state for the existing L2/L1 log viewer.

    Prefer the producer's structured sidecar; old plain L2 logs remain valid.
    Only counters and enumerated operational fields enter JSON snapshots.
    """
    def __init__(self, path, *, workdir=None, total=None):
        path = Path(path)
        if path.is_dir():  # Compatibility for the retired standalone alias.
            path = path / 'build.runtime.log'
        self.path = Path(str(path)[:-6]) if str(path).endswith('.jsonl') else path
        self.workdir = Path(workdir) if workdir is not None else self.path.parent
        self.log = Path(str(self.path) + '.jsonl')
        self.default_total = total
        self.offset = 0
        self.inode = self.state_signature = None
        self.skipping = False
        self.state = {}
        self._reset()

    def _reset(self):
        self.stage, self.status = 'waiting', 'waiting'
        self.dispatch = {'dispatch_status': 'unknown', 'active': None, 'limit': None,
                         'maximum': None, 'queued': None, 'throttles': None, 'cooldown_seconds': 0.}
        self.action = {'total_batches': None, 'committed_batches': 0,
                       'total_sources': None, 'committed_sources': 0}
        self.relation = {'wave': None, 'batch': None, 'total_batches': None,
                         'total_contexts': None, 'committed_contexts': 0}
        self.driver = {'total_windows': None, 'committed_windows': 0, 'failed_windows': 0,
                       'wave': None, 'waves': None, 'stop_reason': None}
        self.blocks = {'total': self.default_total, 'completed': 0, 'failed': 0,
                       'skipped': 0, 'warnings': 0, 'in_flight': 0}
        self.layer = self.l1_phase = None
        self.producer_stopped = False
        self.pipeline_active = False
        self.warning_events = self.error_events = self.review_warnings = 0
        self.cancelled_attempts = 0
        self.recent = deque(maxlen=10)
        self.active_attempts, self.queued_attempts = set(), set()

    def _event(self, row):
        if (not isinstance(row, dict) or not isinstance(row.get('event'), str)
                or row['event'] not in EVENTS):
            return
        name, fields = row['event'], row.get('fields')
        if not isinstance(fields, dict):
            return
        if name in {'process.started', 'pipeline.start', 'pipeline.started'}:
            self._reset()
            self.status = 'running'
            self.pipeline_active = name != 'process.started'
        if name in {'block.progress', 'corpus.progress'}:
            self.layer, self.stage = 'l2', 'extraction'
            self.status = token(fields.get('phase', fields.get('status')), self.status)
            for key in self.blocks:
                self.blocks[key] = number(fields.get(key), self.blocks[key])
        if name == 'pipeline.stage':
            self.pipeline_active = True
            layer = token(fields.get('layer'), self.layer)
            layer = layer.lower() if isinstance(layer, str) else layer
            self.layer = layer if layer in {'l1', 'l2'} else self.layer
            self.stage = token(fields.get('stage', fields.get('phase')), self.stage)
            self.status = token(fields.get('status'), self.status)
            if self.layer == 'l1' and self.stage in {'actions', 'relations'}:
                self.l1_phase = self.stage
        level = token(row.get('level'), 'INFO')
        warning = level == 'WARNING'
        error = level in {'ERROR', 'CRITICAL'}
        if name == 'model.attempt.done':
            if fields.get('error_kind') in {'cancelled', 'interrupted'}:
                self.cancelled_attempts += 1
                error = False
            elif fields.get('error_kind') is not None:
                error = True
        if name == 'process.stopped' and fields.get('error_type') == 'KeyboardInterrupt':
            error = False
        if name == 'memory.index_review_warnings' and number(fields.get('warning_count'), 0):
            warning = True
            self.review_warnings = fields['warning_count']
        self.warning_events += warning
        self.error_events += error
        if name in {'memory.build_heartbeat', 'memory.prepare'}:
            self.stage = token(fields.get('phase'), self.stage)
            self.status = token(fields.get('status'), self.status)
            if name == 'memory.prepare':
                self.layer = 'l1'
        if name == 'memory.source_union.start':
            self.stage = 'source_union'
        if name.startswith('l1.'):
            # The P5 commit driver: one phase, counted in windows.
            self.layer, self.l1_phase, self.stage = 'l1', 'driver', 'driver'
            for key in ('total_windows', 'committed_windows', 'failed_windows', 'wave', 'waves'):
                self.driver[key] = number(fields.get(key), self.driver[key])
            if name == 'l1.run.start':
                self.status, self.driver['stop_reason'] = 'running', None
                self.dispatch.update(dispatch_status='running', limit=number(fields.get('initial')),
                                     maximum=number(fields.get('maximum')))
            elif name == 'l1.run.stopping':
                self.status = 'stopping'
                self.driver['stop_reason'] = token(fields.get('reason'))
            elif name == 'l1.run.end':
                self.status = token(fields.get('status'), self.status)
                self.driver['stop_reason'] = token(fields.get('reason'), None) or self.driver['stop_reason']
        if name in {'memory.build_heartbeat', 'l1.run.heartbeat', 'model.dispatch_limit', 'model.dispatch_pacing'}:
            source = fields.get('model_dispatch') if name.endswith('heartbeat') else fields
            if isinstance(source, dict):
                for key in ('active', 'limit', 'maximum', 'queued', 'throttles'):
                    self.dispatch[key] = number(source.get(key), self.dispatch[key])
                seconds = source.get('cooldown_seconds')
                if type(seconds) in (int, float) and math.isfinite(seconds) and 0 <= seconds <= 10**12:
                    self.dispatch['cooldown_seconds'] = round(float(seconds), 3)
                self.dispatch['dispatch_status'] = token(source.get('dispatch_status'),
                                                         self.dispatch['dispatch_status'])
                if source.get('closed') is True:
                    self.dispatch['dispatch_status'] = 'draining' if source.get('active') else 'closed'
                    self.queued_attempts.clear()
                    if not source.get('active'):
                        self.active_attempts.clear()
        if name == 'memory.build_dispatch':
            self.layer = 'l1'
            self.dispatch.update(dispatch_status='running', limit=number(fields.get('initial')),
                                 maximum=number(fields.get('maximum')))
        if name == 'memory.action_dispatch_stopped':
            self.dispatch['dispatch_status'] = 'draining'
            self.queued_attempts.clear()
            self.dispatch['queued'] = 0
        if name in {'model.attempt.queued', 'model.attempt.start', 'model.attempt.done'}:
            path, attempt = fields.get('path'), number(fields.get('attempt'))
            if isinstance(path, str) and attempt is not None:
                key = hashlib.sha256((path + ':' + str(attempt)).encode()).digest()
                if (name == 'model.attempt.queued' and len(self.queued_attempts) < 256
                        and self.dispatch['dispatch_status'] not in {'draining', 'closed'}):
                    self.queued_attempts.add(key)
                elif name == 'model.attempt.start':
                    self.queued_attempts.discard(key)
                    if len(self.active_attempts) < 256:
                        self.active_attempts.add(key)
                    self.dispatch['active'] = len(self.active_attempts)
                elif name == 'model.attempt.done':
                    self.active_attempts.discard(key)
                    self.dispatch['active'] = len(self.active_attempts)
                self.dispatch['queued'] = len(self.queued_attempts)
        if name == 'memory.action_preflight':
            self.layer, self.l1_phase = 'l1', 'actions'
            self.action.update(total_batches=number(fields.get('batch_count')),
                               total_sources=number(fields.get('source_count')))
        if name == 'memory.action_batch_committed':
            self.layer, self.l1_phase = 'l1', 'actions'
            self.action.update(total_batches=number(fields.get('batch_count'), self.action['total_batches']),
                               committed_batches=number(fields.get('committed'), self.action['committed_batches']),
                               total_sources=number(fields.get('total_sources'), self.action['total_sources']),
                               committed_sources=number(fields.get('committed_sources'), self.action['committed_sources']))
            self.review_warnings = max(self.review_warnings, number(fields.get('cumulative_rejections'), 0))
        if name in {'memory.relation_preflight', 'memory.relation_wave_preflight'}:
            self.layer, self.l1_phase = 'l1', 'relations'
            self.relation.update(wave=number(fields.get('wave'), self.relation['wave']),
                                 batch=number(fields.get('batch'), self.relation['batch']),
                                 total_batches=number(fields.get('batch_count')),
                                 total_contexts=number(fields.get('context_count')),
                                 committed_contexts=0)
        if name == 'memory.relation_scheduler':
            self.layer, self.l1_phase = 'l1', 'relations'
            self.relation['committed_contexts'] = number(fields.get('committed'), self.relation['committed_contexts'])
        if name == 'memory.relation_workers_completed':
            self.relation['committed_contexts'] = number(fields.get('completed_contexts'), self.relation['committed_contexts'])
        if name == 'memory.build_completed':
            self.stage = self.status = 'completed'
            self.dispatch.update(dispatch_status='closed', active=0, queued=0, cooldown_seconds=0.)
        if name in {'process.stopped', 'pipeline.stop', 'pipeline.stopped'}:
            self.producer_stopped = True
            self.pipeline_active = False
            result = token(fields.get('status'))
            if name == 'process.stopped' and fields.get('error_type') == 'KeyboardInterrupt':
                result = 'interrupted'
            self.status = (result if result in {'completed', 'failed', 'interrupted', 'cancelled'} else
                           self.status if self.status == 'completed' else
                           'stopped' if result == 'exited' else 'failed')
            self.dispatch.update(dispatch_status='closed', active=0, queued=0, cooldown_seconds=0.)
        # Only fixed event names and numeric counters enter the terminal. No
        # paths, error messages, source fields or arbitrary strings are copied.
        details = {key: fields[key] for key in ('batch', 'committed', 'batch_count', 'model_rejection_count', 'sequence',
                                                'wave', 'ordinal', 'committed_windows', 'failed_windows')
                   if number(fields.get(key)) is not None}
        if name == 'memory.build_preparation_failed':
            details['error_type'] = token(fields.get('error_type'))
        if name in {'l1.window.failed', 'l1.run.stopping', 'l1.run.end'}:
            details.update({key: token(fields[key]) for key in ('kind', 'stage', 'reason', 'status')
                            if fields.get(key) is not None})
        self.recent.append({'event': name, 'level': 'ERROR' if error else 'WARNING' if warning else 'INFO',
                            **details})

    def consume_text(self, line):
        """Consume legacy text operational fields, never evaluate log content."""
        message = line.split('] ', 1)[-1].strip()
        match = re.match(r'([A-Za-z][A-Za-z0-9_.]*)\s*(.*)', message)
        if not match or match[1] not in EVENTS:
            return
        fields = {}
        numeric = {'total', 'completed', 'failed', 'skipped', 'warnings', 'in_flight',
                   'batch', 'batch_count', 'source_count', 'committed', 'committed_sources',
                   'total_sources', 'cumulative_rejections', 'model_rejection_count',
                   'context_count', 'wave', 'completed_contexts', 'maximum', 'initial',
                   'total_windows', 'committed_windows', 'failed_windows', 'waves'}
        for key, value in re.findall(r'\b([a-z_]+)=([^\s]+)', match[2]):
            if key in numeric and value.isdigit():
                fields[key] = int(value)
            elif key in {'phase', 'stage', 'status', 'layer', 'reason', 'kind'}:
                fields[key] = token(value)
            elif key == 'error_kind':
                fields[key] = None if value == 'None' else token(value)
        level = 'ERROR' if ' ERROR ' in line else 'WARNING' if ' WARNING ' in line else 'INFO'
        self._event({'event': match[1], 'fields': fields, 'level': level})

    def poll(self, *, max_bytes=POLL_BYTES):
        state_path = self.workdir / 'state.json'
        try:
            stat = state_path.stat()
            signature = stat.st_ino, stat.st_size, stat.st_mtime_ns
            if signature != self.state_signature and stat.st_size <= 8 * 1024**2:
                state = json.loads(state_path.read_bytes())
                if isinstance(state, dict):
                    self.state = {key: number(state.get(key)) for key in ('models_called', 'models_reused')}
                    self.state.update(stage=token(state.get('current_stage')), status=token(state.get('status')))
                    self.state_signature = signature
        except (OSError, ValueError):
            pass  # Atomic state replacement may race this read; keep last good counters.
        try:
            structured = self.log.is_file()
            input_path = self.log if structured else self.path
            stat = input_path.stat()
            inode = stat.st_dev, stat.st_ino
            if inode != self.inode or stat.st_size < self.offset:
                self.offset, self.skipping, self.inode = 0, False, inode
                self._reset()
            consumed = 0
            with input_path.open('rb') as stream:
                stream.seek(self.offset)
                while consumed < max_bytes:
                    start = stream.tell()
                    line = stream.readline(MAX_LINE + 1)
                    if not line:
                        break
                    if not line.endswith(b'\n'):
                        if len(line) > MAX_LINE or self.skipping:
                            self.skipping = True
                            self.offset = stream.tell()
                            consumed += len(line)
                            continue
                        self.offset = start  # Incomplete line is retried when its newline arrives.
                        break
                    consumed += len(line)
                    self.offset = stream.tell()
                    if self.skipping:
                        self.skipping = False
                        continue
                    try:
                        if structured:
                            self._event(json.loads(line))
                        else:
                            self.consume_text(line.decode('utf-8', errors='replace'))
                    except (ValueError, UnicodeError):
                        continue
            self.backlog = max(0, stat.st_size - self.offset)
        except OSError:
            self.backlog = 0
        return self.snapshot()

    def snapshot(self):
        stage = self.state.get('stage', self.stage) if self.stage == 'waiting' else self.stage
        status = self.state.get('status', self.status) if self.status == 'waiting' else self.status
        return {'stage': stage, 'status': status,
                'dispatch': dict(self.dispatch), 'action': dict(self.action),
                'layer': self.layer, 'l1_phase': self.l1_phase,
                'blocks': dict(self.blocks), 'relation': dict(self.relation), 'driver': dict(self.driver),
                'models_called': self.state.get('models_called'), 'models_reused': self.state.get('models_reused'),
                'normal_review_warnings': self.review_warnings, 'warning_events': self.warning_events,
                'cancelled_attempts': self.cancelled_attempts,
                'error_events': self.error_events, 'log_backlog_bytes': getattr(self, 'backlog', 0),
                'recent_events': list(self.recent)}


def layer_progress_text(snapshot):
    """Use the existing bottom progress line for whichever layer is active."""
    if snapshot['layer'] != 'l1':
        return 'BLOCKS ' + progress_text({**snapshot['blocks'], 'status': snapshot['status']},
                                        snapshot['blocks']['total'])
    show = lambda value: '?' if value is None else str(value)
    dispatch = snapshot['dispatch']
    backoff = (f" BACKOFF={math.ceil(dispatch['cooldown_seconds'])}s"
               if dispatch.get('cooldown_seconds', 0) > 0 else '')
    if snapshot['l1_phase'] == 'driver':
        driver = snapshot['driver']
        settled = driver['committed_windows'] + driver['failed_windows']
        total = driver['total_windows']
        ratio = min(1, settled / total) if total else 0
        bar = '[' + '#' * int(10 * ratio) + '-' * (10 - int(10 * ratio)) + ']'
        wave = f" W{driver['wave'] + 1}/{show(driver['waves'])}" if driver['wave'] is not None else ''
        stop = f" STOP={driver['stop_reason']}" if driver['stop_reason'] else ''
        return (f"L1 DRIVER{wave} {bar} {settled}/{show(total)} OK={driver['committed_windows']} "
                f"FAIL={driver['failed_windows']} ACTIVE={show(dispatch['active'])}/{show(dispatch['limit'])} "
                f"Q={show(dispatch['queued'])} THR={show(dispatch['throttles'])} ERR={snapshot['error_events']} "
                f"CANCEL={snapshot.get('cancelled_attempts', 0)} {snapshot['status']} "
                f"{dispatch['dispatch_status']}{backoff}{stop}")
    if snapshot['l1_phase'] == 'relations':
        counters = snapshot['relation']
        completed, total = counters['committed_contexts'], counters['total_contexts']
        stage = 'L1 RELATIONS' + (f" W{counters['wave']}" if counters['wave'] is not None else '')
    else:
        counters = snapshot['action']
        completed, total = counters['committed_batches'], counters['total_batches']
        stage = 'L1 ACTIONS' if snapshot['l1_phase'] == 'actions' else 'L1 ' + snapshot['stage']
    ratio = min(1, completed / total) if total else 0
    bar = '[' + '#' * int(10 * ratio) + '-' * (10 - int(10 * ratio)) + ']'
    return (f"{stage} {bar} {completed}/{show(total)} ACTIVE={show(dispatch['active'])}/{show(dispatch['limit'])} "
            f"Q={show(dispatch['queued'])} CALL={show(snapshot['models_called'])} REUSE={show(snapshot['models_reused'])} "
            f"WARN={snapshot['normal_review_warnings']} ERR={snapshot['error_events']} "
            f"CANCEL={snapshot.get('cancelled_attempts', 0)} {dispatch['dispatch_status']}{backoff}")



def follow(path, lines=20, total=None, block_plan=None, attempt=None, *, workdir=None, once=False):
    """Keep progress beneath the live log without modifying its running producer."""
    from collections import deque
    import re
    import shutil

    state = {}
    is_blocks = False
    live = sys.stdout.isatty()
    view = ProgressView(path, workdir=workdir, total=total)
    view.poll(max_bytes=16 * POLL_BYTES)
    if once:
        print(json.dumps(view.snapshot(), ensure_ascii=False, sort_keys=True), flush=True)
        return

    def update(line):
        nonlocal total, is_blocks
        if 'process.started ' in line:
            state['status'] = 'starting'
        if 'process.stopped ' in line:
            state['status'] = 'STOPPED'
        if 'block.progress ' in line:
            phase = re.search(r' phase=(\S+)', line)
            if phase:
                state['status'] = phase.group(1)
            is_blocks = True
            match = re.search(r' total=(\d+)', line)
            if match:
                total = int(match.group(1))
        if not block_plan and ('corpus.progress ' in line or 'block.progress ' in line):
            state.update({key: int(value) for key, value in re.findall(
                r'(completed|failed|skipped|warnings|in_flight)=(\d+)', line)})

    last_refresh = 0
    last_view_refresh = 0
    plan_status = 'planning'
    planned = 0

    def draw():
        nonlocal total, last_refresh, plan_status, planned
        refresh_view()
        if block_plan and time.monotonic() - last_refresh > 1:
            from .block_progress import snapshot

            try:
                counts, total, plan_status, planned = snapshot(block_plan, attempt)
                state.clear()
                state.update(counts)
            except (FileNotFoundError, ValueError):
                total = None
            last_refresh = time.monotonic()
        width = shutil.get_terminal_size().columns
        text = progress_text(state, total)
        if is_blocks:
            text = 'BLOCKS ' + text
        if block_plan:
            text = 'BLOCKS ' + text
            if total is None:
                text = f'BLOCKS total={plan_status} counted={planned} ' + progress_text(state, None)
        if view.layer == 'l1':
            text = layer_progress_text(view.snapshot())
        text = text[:max(1, width - 1)]
        sys.stdout.write('\r\033[2K\033[36m' + text + '\033[0m')
        sys.stdout.flush()

    def refresh_view():
        nonlocal last_view_refresh
        if time.monotonic() - last_view_refresh >= 1:
            view.poll()
            last_view_refresh = time.monotonic()

    def finished():
        refresh_view()
        if view.log.is_file() or workdir is not None:
            # L2 completion is a handoff, not termination of the unified
            # process. Only its outer producer stop ends the viewer.
            return view.producer_stopped and not view.snapshot()['log_backlog_bytes']
        return state.get('status') in {'STOPPED', 'completed', 'completed_with_warnings',
                                       'completed_with_errors', 'failed', 'interrupted', 'awaiting_concept_merge'}

    with Path(path).open(encoding='utf-8') as stream:
        initial = deque(maxlen=lines)
        for line in stream:
            update(line)
            initial.append(line)
        for line in initial:
            print(colorize(line.rstrip('\n')), flush=True)
        if live:
            draw()
        try:
            while True:
                line = stream.readline()
                if line:
                    update(line)
                    if live:
                        sys.stdout.write('\r\033[2K')
                    print(colorize(line.rstrip('\n')), flush=True)
                    if live:
                        draw()
                else:
                    if finished():
                        if live:
                            sys.stdout.write('\n')
                        return
                    time.sleep(0.25)
                    if live:
                        draw()
        except KeyboardInterrupt:
            if live:
                text = layer_progress_text(view.snapshot()) if view.layer == 'l1' else progress_text(state, total)
                sys.stdout.write('\r\033[2K' + text + '\n')
                sys.stdout.flush()


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(description='Live colored logs with a bottom progress bar')
    parser.add_argument('path')
    parser.add_argument('--total', type=int)
    parser.add_argument('--block-plan', type=Path)
    parser.add_argument('--attempt', type=Path)
    parser.add_argument('--workdir', type=Path, help='Optional workflow state directory for L1 model counters')
    parser.add_argument('--once', action='store_true', help='Print one privacy-filtered JSON progress snapshot')
    args = parser.parse_args(argv)
    if args.block_plan and not args.attempt:
        parser.error('--block-plan requires --attempt')
    if args.total is not None and args.total <= 0:
        parser.error('--total must be positive')
    follow(args.path, total=args.total, block_plan=args.block_plan, attempt=args.attempt,
           workdir=args.workdir, once=args.once)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
