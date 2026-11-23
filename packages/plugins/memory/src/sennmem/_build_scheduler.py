"""Work-conserving L1 preparation with ordered, disk-backed result commits.

Only independent preparation runs in workers. The caller owns all graph writes
and observes results in input order. A slow first item cannot occupy the other
worker slots, and later completed payloads never accumulate in Future objects.
Temporary files are execution buffers, not the immutable model journals.
"""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import json
import logging
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from threading import Event, Lock


class SpoolCapacityError(RuntimeError):
    """Preparation stopped before its temporary disk budget could be exceeded."""


def ordered_spooled_map(items, prepare, *, workers, prefix='sennmem-build', progress=None,
                       max_spool_bytes=512 * 1024**2, min_free_bytes=256 * 1024**2,
                       spool_parent=None, stop_event=None, on_failure=None):
    """Yield ``(item, prepare(item))`` in order while refilling any free worker.

    Items and results must be JSON serializable (tuples decode as lists). At
    most ``workers`` preparations run concurrently. Results are serialized by
    their worker, so a completed Future contains only a small sequence number.
    The disk budget includes incomplete files; crossing it, low free disk or
    any preparation failure stops further dispatch immediately. Every started
    preparation then drains before the first exception escapes. No operation
    is retried and content-bound model journals are never modified here.

    ``progress`` is a caller-thread callback receiving integer keyword fields.
    ``queued`` means dispatched work not yet running; undispatched input is not
    materialized. ``ready`` counts disk-backed completed, uncommitted results.
    ``on_failure`` is an optional no-argument callback, called once outside the
    reservation lock. A scoped wire admission controller can cancel its queued
    calls there while allowing already running calls to preserve their journals.
    """
    if type(workers) is not int or not 1 <= workers <= 128:
        raise ValueError('workers must be an integer from 1 to 128')
    if type(max_spool_bytes) is not int or max_spool_bytes <= 0:
        raise ValueError('max_spool_bytes must be a positive integer')
    if type(min_free_bytes) is not int or min_free_bytes < 0:
        raise ValueError('min_free_bytes must be a nonnegative integer')
    stopped = stop_event if stop_event is not None else Event()
    state_lock = Lock()
    state = {'active': 0, 'queued': 0, 'worker_peak': 0, 'dispatched': 0, 'ready': 0,
             'committed': 0, 'spool_bytes': 0}
    errors = []  # At most one failure per running worker; dispatch stops first.
    iterator = iter(items)
    # Preserve mapping insertion order: consumers may turn ordered decision
    # mappings back into audit arrays. Canonical sorting here would silently
    # change that observable serial result.
    encoder = json.JSONEncoder(ensure_ascii=False, sort_keys=False,
                               separators=(',', ':'), allow_nan=False)

    with TemporaryDirectory(prefix=prefix + '-', dir=spool_parent) as temporary:
        root = Path(temporary)

        def fail(error, sequence=None):
            # A short reservation lock excludes racing dispatch. It is never
            # held during a model call, Future wait, or payload serialization.
            with state_lock:
                first_failure = not errors
                if first_failure:
                    errors.append(error)
                stopped.set()
            if first_failure:
                try:
                    from packages.plugins.memory.src.tei_memory.log import event
                    frames, current = [], error.__traceback__
                    while current is not None:
                        code = current.tb_frame.f_code
                        frames.append({'file': Path(code.co_filename).name,
                                       'function': code.co_name, 'line': current.tb_lineno})
                        if len(frames) > 8:
                            del frames[0]
                        current = current.tb_next
                    details = {'error_type': type(error).__name__, 'stack_frames': frames}
                    if sequence is not None:
                        details['sequence'] = sequence
                    event('memory.build_preparation_failed', level=logging.ERROR, **details)
                except BaseException:
                    # Diagnostic logging must not hide the original failure or
                    # prevent the queue-cancellation callback from running.
                    pass
            if first_failure and on_failure is not None:
                try:
                    on_failure()
                except BaseException:
                    # Failure reporting/cleanup must never replace the actual
                    # model, semantic, serialization or resource failure.
                    pass

        def check_disk(additional=0):
            if shutil.disk_usage(root).free - additional < min_free_bytes:
                raise SpoolCapacityError('L1 result spool has insufficient free disk; dispatch stopped and started work drained')

        def write(number, item, result):
            partial = root / f'{number:012d}.partial'
            final = root / f'{number:012d}.json'
            written = 0
            try:
                check_disk()
                with partial.open('xb', buffering=64 * 1024) as stream:
                    # iterencode can return one large string token. Bound the
                    # byte encoding too instead of making another full copy.
                    for text in encoder.iterencode({'item': item, 'result': result}):
                        for start in range(0, len(text), 16_384):
                            chunk = text[start:start + 16_384].encode('utf-8')
                            with state_lock:
                                if state['spool_bytes'] + len(chunk) > max_spool_bytes:
                                    raise SpoolCapacityError('L1 result spool byte limit reached; dispatch stopped and started work drained')
                                state['spool_bytes'] += len(chunk)
                                written += len(chunk)
                            if written // (1024**2) != (written - len(chunk)) // (1024**2):
                                check_disk(len(chunk))
                            stream.write(chunk)
                partial.replace(final)
            except BaseException:
                partial.unlink(missing_ok=True)
                final.unlink(missing_ok=True)
                with state_lock:
                    state['spool_bytes'] -= written
                raise
            return number

        def run(number, item):
            with state_lock:
                state['queued'] -= 1
                state['active'] += 1
                state['worker_peak'] = max(state['worker_peak'], state['active'])
            try:
                result = prepare(item)
                return write(number, item, result)
            except BaseException as error:
                fail(error, number)
                raise
            finally:
                with state_lock:
                    state['active'] -= 1

        futures = {}
        exhausted = False
        next_commit = 0

        def report():
            if progress is not None:
                with state_lock:
                    snapshot = dict(state)
                progress(**snapshot)

        def dispatch(executor):
            nonlocal exhausted
            while len(futures) < workers and not exhausted and not stopped.is_set():
                check_disk()
                try:
                    item = next(iterator)
                except StopIteration:
                    exhausted = True
                    break
                with state_lock:
                    if stopped.is_set():
                        break
                    number = state['dispatched']
                    future = executor.submit(run, number, item)
                    futures[future] = number
                    state['dispatched'] += 1
                    state['queued'] += 1

        try:
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix=prefix) as executor:
                try:
                    dispatch(executor)
                    report()
                    while futures:
                        done, _ = wait(futures, return_when=FIRST_COMPLETED)
                        for future in done:
                            futures.pop(future)
                            # The worker already signalled failure before the
                            # Future became done. Inspect every completed task.
                            try:
                                future.result()
                            except BaseException as error:
                                fail(error)
                            else:
                                state['ready'] += 1
                        if errors:
                            break
                        # Refill before yielding: caller graph commits do not
                        # keep an available model slot idle.
                        dispatch(executor)
                        report()
                        while next_commit < state['dispatched']:
                            path = root / f'{next_commit:012d}.json'
                            if not path.exists():
                                break
                            # A ready file is atomic, but its Future may not yet
                            # have been observed. Leave it for the next wakeup.
                            if next_commit in futures.values():
                                break
                            size = path.stat().st_size
                            with path.open(encoding='utf-8') as stream:
                                payload = json.load(stream)
                            path.unlink()
                            with state_lock:
                                state['spool_bytes'] -= size
                            state['ready'] -= 1
                            yield payload['item'], payload['result']
                            del payload
                            next_commit += 1
                            state['committed'] += 1
                            report()
                    if errors:
                        raise errors[0]
                except BaseException as error:
                    fail(error)
                    raise
                finally:
                    stopped.set()
                    # No lock crosses this wait. Started models finish their
                    # journals, including when the consumer closes the iterator.
                    for future in futures:
                        try:
                            future.result()
                        except BaseException:
                            pass
                        else:
                            state['ready'] += 1
                    futures.clear()
        finally:
            report()
