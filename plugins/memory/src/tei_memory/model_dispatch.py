"""Shared wire admission for scoped builds and per-account/model request pools.

The worker count is a ceiling, not an instruction to launch that many CLI
processes at once. Retries rejoin this queue and never hold a wire permit while
sleeping. Legacy batches adapt concurrency; model pools keep a fixed 64-request
capacity and adapt only dispatch speed. No background workers are created here.
"""
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
from pathlib import Path
from threading import Condition, Lock
import math
import time


class DispatchCancelled(RuntimeError):
    pass


class DispatchAdmissionError(RuntimeError):
    """Nonretryable local admission failure, before a model wire call starts."""

    def __init__(self, reason, queue_seconds):
        self.reason, self.queue_seconds = reason, queue_seconds
        super().__init__(f'Model dispatch {reason} after {queue_seconds:.3f}s; no wire call started')


def retry_after_seconds(value, *, now=None):
    """Parse a Retry-After seconds/date value; malformed hints are ignored."""
    if value is None or isinstance(value, bool):
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        if not isinstance(value, str):
            return None
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            seconds = max(0., date.timestamp() - (time.time() if now is None else now))
        except (TypeError, ValueError, OverflowError):
            return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def resident_bytes(cgroup):
    fields = dict(line.split() for line in (Path(cgroup) / 'memory.stat').read_text().splitlines())
    # File cache is reclaimable; kernel already includes its subcategories.
    return sum(int(fields.get(name, 0)) for name in ('anon', 'kernel', 'sock', 'shmem'))


class AdaptiveDispatch:
    def __init__(self, maximum, *, initial=8, start_interval=.25, cooldown=60.,
                 growth_successes=4, growth_step=2, memory_probe=None, memory_limit=4 * 1024 ** 3,
                 attempt_reserve=128 * 1024 ** 2, queue_timeout=3600.,
                 memory_wait_timeout=30., emit=None, capacity=None,
                 adaptive_pacing=False, recovery_mode='gradual', pacing_only=False):
        if type(maximum) is not int or not 1 <= maximum <= 128:
            raise ValueError('Dispatch maximum must be an integer from 1 to 128')
        if type(initial) is not int or not 1 <= initial <= maximum:
            raise ValueError('Dispatch initial must be between 1 and maximum')
        if capacity is not None and (type(capacity) is not int or capacity < maximum):
            raise ValueError('Dispatch capacity must be an integer at least maximum')
        if type(adaptive_pacing) is not bool:
            raise ValueError('Dispatch adaptive_pacing must be boolean')
        if recovery_mode not in ('gradual', 'fast'):
            raise ValueError('Dispatch recovery_mode must be gradual or fast')
        if type(pacing_only) is not bool:
            raise ValueError('Dispatch pacing_only must be boolean')
        if pacing_only and initial != maximum:
            raise ValueError('Pacing-only dispatch keeps its fixed maximum limit')
        if any(isinstance(v, bool) or not isinstance(v, (float, int)) or not math.isfinite(v) or v < 0
               for v in (start_interval, cooldown)):
            raise ValueError('Dispatch timing must be finite and nonnegative')
        if type(growth_successes) is not int or growth_successes < 1:
            raise ValueError('Dispatch growth_successes must be positive')
        if type(growth_step) is not int or growth_step < 1:
            raise ValueError('Dispatch growth_step must be positive')
        if any(type(v) is not int or v <= 0 for v in (memory_limit, attempt_reserve)):
            raise ValueError('Dispatch memory bounds must be positive integers')
        if any(isinstance(v, bool) or not isinstance(v, (float, int)) or not math.isfinite(v) or v <= 0
               for v in (queue_timeout, memory_wait_timeout)):
            raise ValueError('Dispatch admission timeouts must be finite and positive')
        self.maximum, self.limit = maximum, initial
        self.start_interval, self.cooldown = start_interval, cooldown
        self._base_start_interval = start_interval
        self.adaptive_pacing, self.capacity = adaptive_pacing, capacity
        self.recovery_mode = recovery_mode
        self.pacing_only = pacing_only
        self.growth_successes, self.growth_step, self.memory_probe = growth_successes, growth_step, memory_probe
        self.memory_limit, self.attempt_reserve, self.emit = memory_limit, attempt_reserve, emit
        self.queue_timeout, self.memory_wait_timeout = queue_timeout, memory_wait_timeout
        self._condition = Condition()
        self._queues = {'generation': deque(), 'review': deque()}
        self._active = self._peak = self._admitted = self._completed = 0
        self._successes = self._failures = self._timeouts = self._throttles = self._streak = 0
        self._cancelled = self._unreported = self._cancelled_queued = self._rejected_queued = 0
        self._next_start = self._cooldown_until = 0.
        self._throttle_epoch = 0
        self._review_burst = 0
        self._closed = False
        self._capacity_waiters = 0

    def snapshot(self):
        with self._condition:
            now = time.monotonic()
            waiting = [ticket[1] for queue in self._queues.values() for ticket in queue]
            return {'active': self._active, 'peak_active': self._peak, 'limit': self.limit,
                    'closed': self._closed,
                    'dispatch_status': ('draining' if self._closed and (self._active or waiting) else
                                        'closed' if self._closed else 'running'),
                    'maximum': self.maximum, 'queued': len(waiting),
                    'capacity': self.capacity, 'capacity_waiters': self._capacity_waiters,
                    'start_interval_seconds': self.start_interval,
                    'recovery_mode': self.recovery_mode,
                    'pacing_only': self.pacing_only,
                    'oldest_queue_seconds': round(now - min(waiting), 3) if waiting else 0.,
                    'admitted': self._admitted, 'completed': self._completed,
                    'successes': self._successes, 'failures': self._failures,
                    'timeouts': self._timeouts, 'throttles': self._throttles,
                    'cancelled_attempts': self._cancelled, 'unreported_attempts': self._unreported,
                    'cancelled_before_admission': self._cancelled_queued,
                    'rejected_before_admission': self._rejected_queued,
                    'cooldown_seconds': round(max(0., self._cooldown_until - now), 3)}

    def _head(self):
        review, generation = self._queues['review'], self._queues['generation']
        if review and (not generation or self._review_burst < 3):
            return review[0]
        return generation[0] if generation else None

    @contextmanager
    def attempt(self, *, kind='generation', cancel_event=None):
        group = 'review' if 'review' in kind else 'generation'
        ticket = (object(), time.monotonic())
        acquired = False
        memory_stalled_since = None
        with self._condition:
            # Callers apply backpressure here without adding a queue ticket or
            # spawning a thread. Capacity includes queued and active requests.
            self._capacity_waiters += 1
            try:
                while self.capacity is not None and self._active + sum(map(len, self._queues.values())) >= self.capacity:
                    if self._closed or (cancel_event is not None and cancel_event.is_set()):
                        self._cancelled_queued += 1
                        raise DispatchCancelled('Model dispatch cancelled before capacity admission')
                    elapsed = time.monotonic() - ticket[1]
                    if elapsed >= self.queue_timeout:
                        self._rejected_queued += 1
                        raise DispatchAdmissionError('queue_timeout', elapsed)
                    self._condition.wait(min(.1, self.queue_timeout - elapsed))
            finally:
                self._capacity_waiters -= 1
            self._queues[group].append(ticket)
            try:
                while True:
                    if self._closed or (cancel_event is not None and cancel_event.is_set()):
                        self._cancelled_queued += 1
                        raise DispatchCancelled('Model dispatch cancelled before wire admission')
                    now = time.monotonic()
                    elapsed = now - ticket[1]
                    if elapsed >= self.queue_timeout:
                        self._rejected_queued += 1
                        raise DispatchAdmissionError('queue_timeout', elapsed)
                    if (self._head() is ticket and self._active < self.limit
                            and now >= max(self._next_start, self._cooldown_until)):
                        memory_ok = (self.memory_probe is None or
                                     self.memory_probe() + self.attempt_reserve <= self.memory_limit)
                        if memory_ok:
                            self._queues[group].popleft()
                            self._active += 1
                            self._admitted += 1
                            self._peak = max(self._peak, self._active)
                            self._next_start = now + self.start_interval
                            self._review_burst = self._review_burst + 1 if group == 'review' else 0
                            epoch = self._throttle_epoch
                            acquired = True
                            self._condition.notify_all()
                            break
                        if self._active == 0:
                            # With no active model there is no pending completion
                            # that can release model memory. Fail finitely rather
                            # than leaving every started pipeline in drain forever.
                            if memory_stalled_since is None:
                                memory_stalled_since = now
                            if now - memory_stalled_since >= self.memory_wait_timeout:
                                self._rejected_queued += 1
                                raise DispatchAdmissionError('resource_wait_timeout', elapsed)
                        else:
                            memory_stalled_since = None
                    else:
                        memory_stalled_since = None
                    remaining = self.queue_timeout - elapsed
                    if memory_stalled_since is not None:
                        remaining = min(remaining, self.memory_wait_timeout - (now - memory_stalled_since))
                    self._condition.wait(min(.1, max(.001, remaining)))
            finally:
                if not acquired:
                    self._queues[group].remove(ticket)
                    self._condition.notify_all()
        lease = _Lease(self, time.monotonic() - ticket[1], epoch)
        try:
            yield lease
        except BaseException as error:
            if not lease._finished:
                cancelled = isinstance(error, (DispatchCancelled, KeyboardInterrupt, SystemExit))
                lease.finish({'error_kind': 'cancelled' if cancelled else 'attempt_exception'})
            raise
        finally:
            if not lease._finished:
                lease.finish({'error_kind': 'unreported'})
            with self._condition:
                self._active -= 1
                self._completed += 1
                self._condition.notify_all()

    def _finish(self, result, epoch):
        changed = False
        with self._condition:
            previous, now = self.limit, time.monotonic()
            previous_interval, previous_cooldown = self.start_interval, self._cooldown_until
            error = result.get('error_kind')
            # Startup catalog warnings do not prove inference throttling.
            throttled = result.get('rate_limited') is True and error != 'process_terminated'
            if error is None:
                self._successes += 1
                # Responses from the already-running cohort do not show that
                # reduced admission has recovered, even if they arrive late.
                if now >= self._cooldown_until and epoch == self._throttle_epoch:
                    if self.recovery_mode == 'fast':
                        self.limit = self.maximum
                        self.start_interval = self._base_start_interval
                        self._next_start = min(self._next_start, now + self.start_interval)
                        self._streak = 0
                    else:
                        self._streak += 1
                    if self.recovery_mode == 'gradual' and self._streak >= self.growth_successes:
                        self.limit = min(self.maximum, self.limit + self.growth_step)
                        if self.adaptive_pacing:
                            self.start_interval = max(self._base_start_interval, self.start_interval * .8)
                        self._streak = 0
            elif error in ('cancelled', 'interrupted', 'unreported'):
                if error == 'unreported':
                    self._unreported += 1
                else:
                    self._cancelled += 1
                self._streak = 0
            else:
                self._failures += 1
                # Growth requires consecutive successful wire outcomes, even
                # when a failure was neither a timeout nor rate limiting.
                self._streak = 0
                if error == 'timeout':
                    self._timeouts += 1
                if throttled:
                    self._throttles += 1
                if throttled:
                    # A timeout can mean a large generation, not congestion.
                    # Reduce admission only on explicit inference throttling.
                    # A burst of old failures causes one reduction per cooldown.
                    if now >= self._cooldown_until:
                        if not self.pacing_only:
                            self.limit = max(1, self.limit // 2)
                        if self.adaptive_pacing:
                            self.start_interval = min(30., max(.25, self.start_interval * 2))
                    retry_after = retry_after_seconds(result.get('retry_after_seconds')) or 0.
                    self._cooldown_until = max(self._cooldown_until, now + max(self.cooldown, retry_after))
                    self._throttle_epoch += 1
                    self._streak = 0
            changed = (self.limit != previous or (self.pacing_only and
                (self.start_interval != previous_interval or self._cooldown_until != previous_cooldown)))
            self._condition.notify_all()
        if changed and self.emit is not None:
            if self.pacing_only:
                self.emit('model.dispatch_pacing', previous_start_interval_seconds=previous_interval,
                          **self.snapshot())
            else:
                self.emit('model.dispatch_limit', previous=previous, **self.snapshot())

    def close(self):
        with self._condition:
            self._closed = True
            self._condition.notify_all()


class _Lease:
    def __init__(self, controller, queue_seconds, epoch):
        self.controller, self.queue_seconds, self._finished = controller, queue_seconds, False
        self._epoch = epoch

    def finish(self, result):
        if self._finished:
            raise RuntimeError('A model attempt can only finish once')
        self._finished = True
        self.controller._finish(result, self._epoch)


_scope_lock = Lock()
_active_dispatch = None
_model_scope = ContextVar('tei_model_dispatch', default=None)
_model_pools_lock = Lock()
_model_pools = {}


def model_pool_key(provider, model):
    """Opaque account/model identity; never expose credentials in diagnostics.

    Purpose and reasoning are deliberately absent: calls to the same provider
    account and model consume the same pool. Distinct provider configurations,
    including different account credentials, never accidentally share a pool.
    """
    if not isinstance(provider, dict) or not isinstance(model, str) or not model.strip():
        raise ValueError('A provider mapping and nonempty model are required')
    encoded = json.dumps({'provider': provider, 'model': model}, sort_keys=True,
                         separators=(',', ':'), allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def get_model_dispatch(provider, model):
    """Return one process-local bounded pool for the selected account/model."""
    key = model_pool_key(provider, model)
    with _model_pools_lock:
        controller = _model_pools.get(key)
        if controller is None:
            from .log import event
            controller = AdaptiveDispatch(64, initial=64, capacity=64,
                                          start_interval=0., adaptive_pacing=True,
                                          recovery_mode='fast', pacing_only=True,
                                          emit=lambda name, **fields: event(name, model_pool=key, **fields))
            _model_pools[key] = controller
        return controller


def model_dispatch_snapshots():
    with _model_pools_lock:
        pools = tuple(_model_pools.items())
    return {key: controller.snapshot() for key, controller in pools}


@contextmanager
def use_model_dispatch(provider, model):
    """Select a model pool for existing transports without creating workers.

    An explicit historical batch scope retains its own memory/admission policy.
    Otherwise pools persist across calls so throttling survives the next task.
    """
    controller = _active_dispatch or get_model_dispatch(provider, model)
    token = _model_scope.set(controller)
    try:
        yield controller
    finally:
        _model_scope.reset(token)


def get_active_dispatch():
    return _model_scope.get() or _active_dispatch


@contextmanager
def use_dispatch(controller):
    global _active_dispatch
    with _scope_lock:
        if _active_dispatch is not None:
            raise RuntimeError('An adaptive model dispatch scope is already active')
        _active_dispatch = controller
    try:
        yield controller
    finally:
        controller.close()
        with _scope_lock:
            _active_dispatch = None
