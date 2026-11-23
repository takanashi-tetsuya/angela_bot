"""Bounded speculative review calls with ordered consumption and full draining."""
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import copy_context


def validate_review_concurrency(value):
    if type(value) is not int or not 1 <= value <= 32:
        raise ValueError('review_concurrency must be an integer in 1..32')
    return value


class ReviewCalls:
    """Only independent ready reviews overlap; callers apply results in order.

    No source store or repository is accessed here. Each call journals its own
    immutable request/result. On failure all submitted calls finish before the
    caller can release job ownership or publish a result.
    """
    def __init__(self, count, call, concurrency):
        self.concurrency = validate_review_concurrency(concurrency)
        self.count, self.call = count, call
        self.pending = {}
        self.executor = None

    def __enter__(self):
        if self.concurrency > 1:
            self.executor = ThreadPoolExecutor(max_workers=self.concurrency,
                                               thread_name_prefix='growth-review')
        return self

    def get(self, position, *, ready=lambda position: True):
        for index in range(position, self.count):
            if len(self.pending) >= self.concurrency:
                break
            if index in self.pending or not ready(index):
                continue
            context = copy_context()
            if self.executor is None:
                future = Future()
                try:
                    future.set_result(context.run(self.call, index))
                except BaseException as error:
                    future.set_exception(error)
            else:
                future = self.executor.submit(context.run, self.call, index)
            self.pending[index] = future
        if position not in self.pending:
            raise ValueError('A review cannot run before its dependencies are accepted')
        return self.pending.pop(position).result()

    def __exit__(self, exc_type, exc, traceback):
        if self.executor is not None:
            self.executor.shutdown(wait=True, cancel_futures=False)
        return False
