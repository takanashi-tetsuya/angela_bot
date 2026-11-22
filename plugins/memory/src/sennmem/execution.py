"""Per-request limits and an auditable ledger of actual model dispatches."""
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
import json
import threading
import time
from uuid import uuid4


_current = ContextVar('sennmem_request_execution', default=None)


class ExecutionStopped(RuntimeError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def get_current_execution():
    return _current.get()


class RequestExecution:
    def __init__(self, request, *, clock=time.monotonic, ledger_path=None):
        self.request_id = request.request_id
        self.limits = request.budget
        self.clock, self.started = clock, clock()
        self.deadline = self.started + self.limits.time_seconds
        self.cancel_event = threading.Event()
        self.lock = threading.RLock()
        self.records = []
        self.calls = self.input_characters = self.output_characters = 0
        self.stop_reason = None
        self._timer = None
        self.ledger_path = ledger_path

    def persist(self):
        if self.ledger_path is not None:
            from .model_journal import atomic_json
            self.ledger_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            atomic_json(self.ledger_path, self.to_dict())

    def _expire(self):
        with self.lock:
            self.stop_reason = self.stop_reason or 'time_limit'
            self.cancel_event.set()

    def close(self):
        if self._timer is not None:
            self._timer.cancel()
        self.persist()

    @contextmanager
    def activate(self):
        token = _current.set(self)
        try:
            yield self
        finally:
            _current.reset(token)

    def cancel(self):
        with self.lock:
            self.cancel_event.set()
            self.stop_reason = self.stop_reason or 'cancelled'

    def checkpoint(self):
        with self.lock:
            if self.cancel_event.is_set():
                self.stop_reason = self.stop_reason or 'cancelled'
            elif self.clock() >= self.deadline:
                self.stop_reason = self.stop_reason or 'time_limit'
                self.cancel_event.set()
            if self.stop_reason:
                raise ExecutionStopped(self.stop_reason)

    def remaining_seconds(self):
        return max(0., self.deadline - self.clock())

    def call_model(self, model, payload, *, purpose='exploration'):
        """ConfiguredModel accounts at each wire call, including batched calls."""
        from .concurrency import bounded_call, permit_held
        def invoke():
            with self.activate():
                if getattr(model, 'accounts_wire_calls', False):
                    self.checkpoint()
                    return model.request(payload)
                return self.call_wire(lambda: model.request(payload), payload, purpose=purpose)
        if permit_held():
            return invoke()
        return bounded_call(invoke, concurrency=32)

    def call_wire(self, function, payload, *, purpose, maximum_attempts=1, report=None):
        self.checkpoint()
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False)
        with self.lock:
            if self.calls + maximum_attempts > self.limits.model_calls:
                self.stop_reason = 'model_call_limit'
            elif self.input_characters + len(encoded) * maximum_attempts > self.limits.input_characters:
                self.stop_reason = 'input_limit'
            elif self.output_characters >= self.limits.output_characters:
                self.stop_reason = 'output_limit'
            if self.stop_reason:
                raise ExecutionStopped(self.stop_reason)
            self.calls += maximum_attempts
            self.input_characters += len(encoded) * maximum_attempts
            row = {'id': uuid4().hex, 'purpose': purpose, 'task': payload.get('task'),
                   'reserved_attempts': maximum_attempts, 'attempts': None,
                   'input_characters_per_attempt': len(encoded), 'output_characters': None,
                   'status': 'dispatched', 'remote_completion': 'unknown',
                   'started_seconds': self.clock() - self.started}
            self.records.append(row)
            self.persist()
            if self._timer is None:
                self._timer = threading.Timer(self.remaining_seconds(), self._expire)
                self._timer.daemon = True
                self._timer.start()
        output, error = None, None
        try:
            output = function()
            return_value = output
        except BaseException as exc:
            error = exc
        finally:
            try:
                actual = report() if report is not None else None
            except Exception:
                actual = None
            reported_attempts = actual.get('attempts') if isinstance(actual, dict) else None
            attempts = len(reported_attempts) if isinstance(reported_attempts, list) else None
            if attempts is None and error is None and maximum_attempts == 1:
                attempts = 1
            with self.lock:
                if attempts is not None:
                    if attempts > maximum_attempts:
                        self.stop_reason = 'transport_attempt_limit_violation'
                    self.calls += attempts - maximum_attempts
                    self.input_characters += len(encoded) * (attempts - maximum_attempts)
                received = output.get('output', output) if isinstance(output, dict) else output
                logical_size = len(json.dumps(received, ensure_ascii=False, allow_nan=False)) if error is None else 0
                reported_size = actual.get('output_characters_received') if isinstance(actual, dict) else None
                if type(reported_size) is int and reported_size >= 0:
                    size = max(reported_size, logical_size)
                else:
                    size = logical_size
                self.output_characters += size
                row.update(attempts=attempts, output_characters=size,
                           finished_seconds=self.clock() - self.started,
                           status='failed' if error else 'completed',
                           remote_completion=('not_started' if attempts == 0 else
                                              'completed' if error is None else 'unknown'))
                if error is not None:
                    row['error_type'] = type(error).__name__
                if self.output_characters > self.limits.output_characters:
                    self.stop_reason = self.stop_reason or 'output_limit'
                self.persist()
        if error is not None:
            # Transports normally report their own cancellation exception.
            # Convert it to the request-level stop contract after preserving its
            # ledger, so the caller can return earlier partial evidence.
            try:
                self.checkpoint()
            except ExecutionStopped as stopped:
                # Keep the transport's structured proof when a time slice
                # expires while waiting for admission. Consumers may retain a
                # previously throttled request only when this report explicitly
                # proves no dispatch; cancellation alone proves nothing.
                if isinstance(actual, dict):
                    stopped.report = deepcopy(actual)
                raise stopped from error
            raise error
        try:
            self.checkpoint()
        except ExecutionStopped:
            with self.lock:
                row['status'] = 'late_result_discarded'
                self.persist()
            raise
        return return_value

    def to_dict(self):
        with self.lock:
            return {'request_id': self.request_id, 'calls_charged': self.calls,
                    'input_characters_charged': self.input_characters,
                    'output_characters_received': self.output_characters,
                    'elapsed_seconds': self.clock() - self.started,
                    'stop_reason': self.stop_reason, 'ledger': deepcopy(self.records),
                    'remote_cancellation_guaranteed': False}


class ExecutionModel:
    def __init__(self, backend, execution):
        self.backend, self.execution = backend, execution
        self.purpose = getattr(backend, 'purpose', 'exploration')

    def request(self, payload):
        return self.execution.call_model(self.backend, payload, purpose=self.purpose)
