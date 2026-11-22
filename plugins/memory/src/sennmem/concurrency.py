"""Bounded, process-wide L1 model work; no model or source configuration here."""
from concurrent.futures import ThreadPoolExecutor, wait
from collections import deque
from contextvars import ContextVar, copy_context
from pathlib import Path
import os
import re
import threading


ENV_NAME = 'SENNMEM_EXPLORATION_CONCURRENCY'
MAX_CONCURRENCY = 32
_condition = threading.Condition()
_active = 0
_executor = None
_waiting = deque()
_by_request = {}
_active_limits = {}
_permit_depth = ContextVar('sennmem_model_permit_depth', default=0)


def permit_held():
    return _permit_depth.get() > 0


def validate_concurrency(value):
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_CONCURRENCY:
        raise ValueError(f'{ENV_NAME} must be an integer in 1..{MAX_CONCURRENCY}')
    return value


def exploration_concurrency(env_path=None):
    """Read only the named setting, with process environment taking precedence.

    This follows the existing .env option reader; it does not evaluate a shell,
    interpolate other variables, or load unrelated application values.
    """
    value = os.environ.get(ENV_NAME)
    if value is None:
        path = Path(env_path) if env_path is not None else Path(__file__).resolve().parents[2] / '.env'
        if path.is_file():
            found = []
            for line in path.read_text(encoding='utf-8').splitlines():
                key, separator, setting = line.strip().partition('=')
                if separator and key.strip() == ENV_NAME:
                    found.append(setting.strip().strip('\"\''))
            if len(found) > 1:
                raise ValueError(f'{ENV_NAME} must appear only once in .env')
            value = found[0] if found else None
    if value is None:
        return 1
    if not isinstance(value, str) or re.fullmatch(r'[0-9]+', value) is None:
        raise ValueError(f'{ENV_NAME} must be an integer in 1..{MAX_CONCURRENCY}')
    return validate_concurrency(int(value))


def _acquire(limit):
    global _active
    from .execution import get_current_execution, ExecutionStopped
    execution = get_current_execution()
    owner = execution.request_id if execution is not None else None
    quota = execution.limits.per_request_concurrency if execution is not None else limit
    ticket = object()
    with _condition:
        if execution is not None:
            execution.checkpoint()
            if sum(row[1] == owner for row in _waiting) >= execution.limits.queue_limit:
                with execution.lock:
                    execution.stop_reason = execution.stop_reason or 'queue_limit'
                    execution.cancel_event.set()
                raise ExecutionStopped(execution.stop_reason)
        _waiting.append((ticket, owner, min(limit, quota), limit))
        try:
            while True:
                if execution is not None:
                    execution.checkpoint()
                # FIFO among eligible request tickets. A saturated request
                # never blocks a different request that still has a quota.
                eligible = next((row for row in _waiting
                                 if row[1] is None or _by_request.get(row[1], 0) < row[2]), None)
                # A concurrency=1 request serializes its own decisions; it
                # must not wait for every unrelated concurrency=32 request to
                # become idle. A common configured N still caps the process at
                # N; mixed callers share the largest current declaration, <=32.
                capacity = min(MAX_CONCURRENCY, max([*_active_limits, *(row[3] for row in _waiting)]))
                if (_active < capacity and eligible is not None
                        and eligible[0] is ticket):
                    _waiting.remove(eligible)
                    _active += 1
                    _by_request[owner] = _by_request.get(owner, 0) + 1
                    _active_limits[limit] = _active_limits.get(limit, 0) + 1
                    _condition.notify_all()
                    return owner, limit
                _condition.wait(timeout=.05)
        finally:
            for row in list(_waiting):
                if row[0] is ticket:
                    _waiting.remove(row)
                    _condition.notify_all()


def _release(lease):
    global _active
    owner, limit = lease
    with _condition:
        _active -= 1
        remaining = _by_request.get(owner, 0) - 1
        if remaining > 0:
            _by_request[owner] = remaining
        else:
            _by_request.pop(owner, None)
        limit_count = _active_limits[limit] - 1
        if limit_count:
            _active_limits[limit] = limit_count
        else:
            del _active_limits[limit]
        _condition.notify_all()


def bounded_call(function, *, concurrency):
    """A synchronous seed request shares the same permits as branch decisions."""
    owner = _acquire(validate_concurrency(concurrency))
    token = _permit_depth.set(_permit_depth.get() + 1)
    try:
        return function()
    finally:
        _permit_depth.reset(token)
        _release(owner)


def submit_decision(function, *, concurrency):
    """Reserve before submission, so neither the pool nor its queue can grow unbounded.

    All requests share one pool and one permit count. With a common configured
    value N there are at most N pending/running calls process-wide, never N per
    request. Different explicitly supplied limits still share the hard cap 32.
    """
    global _executor
    concurrency = validate_concurrency(concurrency)
    owner = _acquire(concurrency)
    context = copy_context()
    release_lock = threading.Lock()
    released = False

    def release_once():
        nonlocal released
        with release_lock:
            if not released:
                released = True
                _release(owner)

    try:
        with _condition:
            if _executor is None:
                _executor = ThreadPoolExecutor(max_workers=MAX_CONCURRENCY,
                                               thread_name_prefix='sennmem-l1')
            executor = _executor

        def run():
            def invoke():
                token = _permit_depth.set(_permit_depth.get() + 1)
                try:
                    return function()
                finally:
                    _permit_depth.reset(token)
            try:
                return context.run(invoke)
            finally:
                release_once()

        future = executor.submit(run)

        def release_cancelled(completed):
            # A successfully cancelled pending future never enters run().
            # If it is already running, cancellation fails and run's finally
            # remains responsible. All paths share an exactly-once release.
            if completed.cancelled():
                release_once()

        future.add_done_callback(release_cancelled)
        return future
    except BaseException:
        release_once()
        raise


def finish_decisions(futures):
    """Drain even after a failure; no worker outlives a failed retrieval call."""
    wait(futures)
    # Read in dispatch order to make exception choice and commits reproducible.
    return [future.result() for future in futures]
