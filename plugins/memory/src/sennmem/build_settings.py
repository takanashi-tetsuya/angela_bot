"""Shared, nonsecret L1 build concurrency settings for every entry point.

Only application options in the repository .env or process environment are
read. Importing this module never loads model configuration or model runtimes.
"""
from __future__ import annotations

import os
from pathlib import Path


WORKERS_KEY = 'SENNMEM_INDEX_BUILD_CONCURRENCY'
REPOSITORY_ROOT = Path(__file__).resolve().parents[2]


def build_workers(explicit=None, *, env_path=None, environ=None):
    """CLI override, process environment, repository .env, then safe API default."""
    if explicit is not None:
        if type(explicit) is not int or not 1 <= explicit <= 128:
            raise ValueError('Index build concurrency must be an integer from 1 to 128')
        return explicit
    environment = os.environ if environ is None else environ
    value = environment.get(WORKERS_KEY)
    if value is None:
        path = Path(env_path) if env_path is not None else REPOSITORY_ROOT / '.env'
        if path.is_file():
            for line in path.read_text(encoding='utf-8').splitlines():
                key, separator, setting = line.strip().partition('=')
                if separator and key.strip() == WORKERS_KEY:
                    value = setting.strip().strip('\"\'')
    if value is None:
        return 1
    if not isinstance(value, str) or not value.strip().isdigit() or not 1 <= int(value) <= 128:
        raise ValueError(WORKERS_KEY + ' must be an integer from 1 to 128')
    return int(value)


def dispatch_settings(workers, *, env_path=None, environ=None):
    """Read shared warm-start and pacing settings, bounded by worker ceiling."""
    environment = os.environ if environ is None else environ
    path = Path(env_path) if env_path is not None else REPOSITORY_ROOT / '.env'
    local = {}
    if path.is_file():
        for line in path.read_text(encoding='utf-8').splitlines():
            key, separator, value = line.strip().partition('=')
            if separator:
                local[key.strip()] = value.strip().strip('\"\'')
    initial_key, interval_key = ('SENNMEM_INDEX_BUILD_INITIAL_CONCURRENCY',
                                 'SENNMEM_INDEX_BUILD_START_INTERVAL')
    initial = environment.get(initial_key, local.get(initial_key, '8'))
    interval = environment.get(interval_key, local.get(interval_key, '0.25'))
    if not isinstance(initial, str) or not initial.isdigit() or not 1 <= int(initial) <= 128:
        raise ValueError(initial_key + ' must be an integer from 1 to 128')
    try:
        interval = float(interval)
    except (ValueError, TypeError):
        raise ValueError(interval_key + ' must be between 0 and 60 seconds') from None
    if not 0 <= interval <= 60:
        raise ValueError(interval_key + ' must be between 0 and 60 seconds')
    return {'initial': min(workers, int(initial)), 'start_interval': interval}
