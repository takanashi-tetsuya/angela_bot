"""One shared model-admission and offline-catalog scope for L1 builds.

The scope uses the existing application logger.  It neither opens a logging
session nor changes process or host resource controls.  Injected backends may
disable setup, and nested builds reuse their caller's controller and catalogs.
"""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
from copy import deepcopy
from fractions import Fraction
import os
from pathlib import Path
from threading import Lock

from .build_settings import build_workers, dispatch_settings


_GIB = 1024 ** 3
_MIB = 1024 ** 2
_SCOPE_LOCK = Lock()
_ACTIVE_EXECUTION = None


def _current_resource_limits(*, cgroup_file=Path('/proc/self/cgroup'),
                             cgroup_root=Path('/sys/fs/cgroup'), affinity=None):
    """Read the effective finite cgroup limits and this process's CPU affinity."""
    entries = [line.split(':', 2) for line in Path(cgroup_file).read_text().splitlines()]
    locations = [row[2] for row in entries if len(row) == 3 and row[:2] == ['0', '']]
    if len(locations) != 1 or not locations[0].startswith('/'):
        raise ValueError('Model build requires a finite cgroup v2 resource scope')
    root = Path(cgroup_root).resolve()
    directory = (root / locations[0].lstrip('/')).resolve()
    if not directory.is_relative_to(root):
        raise ValueError('Model build resource scope escapes the cgroup root')
    candidates = {name: [] for name in ('memory.max', 'memory.swap.max', 'pids.max', 'cpu.max')}
    current = directory
    while True:
        for name in candidates:
            try:
                value = (current / name).read_text().strip()
            except FileNotFoundError:
                if current != root:
                    raise
                # The hierarchy root need not expose controller limits.
                continue
            if name == 'cpu.max':
                fields = value.split()
                if len(fields) != 2 or not fields[1].isdigit() or int(fields[1]) <= 0:
                    raise ValueError('Model build has an invalid cpu.max')
                quota, period = fields
                if quota != 'max':
                    if not quota.isdigit() or int(quota) <= 0:
                        raise ValueError('Model build has an invalid cpu.max')
                    candidates[name].append((int(quota), int(period)))
            elif value != 'max':
                if not value.isdigit() or (int(value) == 0 and name != 'memory.swap.max'):
                    raise ValueError('Model build has an invalid ' + name)
                candidates[name].append((int(value), current))
        if current == root:
            break
        current = current.parent
    if any(not values for values in candidates.values()):
        raise ValueError('Model build requires finite cgroup v2 resource limits')
    maximum, scope = min(candidates['memory.max'], key=lambda row: row[0])
    quota, period = min(candidates['cpu.max'], key=lambda row: Fraction(*row))
    return {'cgroup': str(scope), 'memory_max_bytes': maximum,
            'memory_swap_max_bytes': min(row[0] for row in candidates['memory.swap.max']),
            'tasks_max': min(row[0] for row in candidates['pids.max']),
            'cpu_quota': quota, 'cpu_period': period,
            'cpu_affinity': sorted(os.sched_getaffinity(0) if affinity is None else affinity)}


def _memory_settings(limits):
    from packages.plugins.memory.src.tei_memory.model_dispatch import resident_bytes

    limits = _current_resource_limits() if limits is None else limits
    maximum = limits.get('memory_max_bytes')
    if type(maximum) is not int or not 0 < maximum <= 6 * _GIB:
        raise ValueError('Model build requires a finite memory cap no larger than 6 GiB')
    swap, tasks = limits.get('memory_swap_max_bytes'), limits.get('tasks_max')
    quota, period, cpus = (limits.get('cpu_quota'), limits.get('cpu_period'),
                            limits.get('cpu_affinity'))
    if (type(swap) is not int or swap != 0 or type(tasks) is not int or not 0 < tasks <= 4096
            or type(quota) is not int or type(period) is not int
            or quota <= 0 or period <= 0 or quota > 2 * period
            or not isinstance(cpus, (list, tuple, set, frozenset)) or not 1 <= len(cpus) <= 2
            or any(type(cpu) is not int or cpu < 0 for cpu in cpus)
            or len(set(cpus)) != len(cpus)):
        raise ValueError('Model build requires no swap, at most two CPUs and at most 4096 tasks')
    threshold = min(4 * _GIB, maximum - 512 * _MIB)
    if threshold < 256 * _MIB:
        raise ValueError('Build memory cap leaves insufficient room for model admission')
    scope = limits.get('cgroup')
    if not isinstance(scope, (str, Path)) or not str(scope):
        raise ValueError('Model build requires its cgroup resident-memory probe')
    return {'memory_limit': threshold,
            'memory_probe': lambda: resident_bytes(scope)}


def _catalog_specs(configuration):
    from packages.plugins.memory.src.tei_memory.model_catalog import _executable_identity

    executables = {}
    for purpose in ('main_extraction', 'main_review', 'lightweight'):
        setting = configuration['purposes'][purpose]
        if not setting['enabled']:
            continue
        provider = next(provider for provider in configuration['provider']
                        if provider['name'] == setting['provider'])
        if provider['type'] == 'codex_cli':
            identity = _executable_identity(provider['executable'])
            executables.setdefault(identity, set()).add(setting['model'])
    return {identity[0]: models for identity, models in executables.items()}


@contextmanager
def model_build_scope(workers, workdir, model_config, *, limits=None, enabled=True):
    """Yield ``{'controller': controller_or_none, 'catalogs': metadata_list}``.

    An existing controller remains owned by the caller.  With setup disabled,
    no provider configuration, catalog exporter or resource probe is accessed.
    New real scopes require finite memory/CPU/task caps and no swap, and leave
    a resident reserve.  They only read resource controls, never change them.
    """
    global _ACTIVE_EXECUTION
    from packages.plugins.memory.src.tei_memory.model_dispatch import AdaptiveDispatch, get_active_dispatch, use_dispatch

    active = get_active_dispatch()
    if active is not None:
        with _SCOPE_LOCK:
            catalogs = (_ACTIVE_EXECUTION[1] if _ACTIVE_EXECUTION is not None
                        and _ACTIVE_EXECUTION[0] is active else [])
            result = {'controller': active, 'catalogs': deepcopy(catalogs)}
        yield result
        return
    if not enabled:
        yield {'controller': None, 'catalogs': []}
        return
    if model_config is None:
        raise ValueError('Model build requires an explicit model configuration')
    workers = build_workers(workers)
    options = dispatch_settings(workers)
    memory = _memory_settings(limits)
    from packages.plugins.memory.src.tei_memory.log import event
    from packages.plugins.memory.src.tei_memory.model_catalog import use_bundled_model_catalog
    from packages.plugins.memory.src.tei_memory.model_config import load_model_config

    configuration = load_model_config(model_config)
    controller = AdaptiveDispatch(workers, **options, **memory, emit=event)
    catalogs = []
    with ExitStack() as stack:
        stack.enter_context(use_dispatch(controller))
        for executable, models in _catalog_specs(configuration).items():
            catalogs.append(stack.enter_context(use_bundled_model_catalog(
                executable, Path(workdir).expanduser().resolve().parent /
                '.cache/sennmem/codex-model-catalog', tuple(sorted(models)))))
        with _SCOPE_LOCK:
            _ACTIVE_EXECUTION = controller, catalogs
        try:
            event('memory.build_dispatch', maximum=workers, **options)
            yield {'controller': controller, 'catalogs': deepcopy(catalogs)}
        finally:
            with _SCOPE_LOCK:
                _ACTIVE_EXECUTION = None
