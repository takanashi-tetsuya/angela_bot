"""Shared, nonsecret L1 build concurrency settings for every entry point.

Settings come from the application .env or process environment.
Importing this module never loads model configuration or model runtimes.
"""
from __future__ import annotations

from packages.plugins.memory.local_settings import local_option


WORKERS_KEY = 'SENNMEM_INDEX_BUILD_CONCURRENCY'


def build_workers(explicit=None, *, env_path=None, environ=None):
    """CLI override, process environment, application .env, then the API default."""
    if explicit is not None:
        if type(explicit) is not int or not 1 <= explicit <= 128:
            raise ValueError('Index build concurrency must be an integer from 1 to 128')
        return explicit
    value = local_option(WORKERS_KEY, environ=environ, env_path=env_path)
    if value is None:
        return 1
    if not isinstance(value, str) or not value.strip().isdigit() or not 1 <= int(value) <= 128:
        raise ValueError(WORKERS_KEY + ' must be an integer from 1 to 128')
    return int(value)


def dispatch_settings(workers, *, env_path=None, environ=None):
    """Read shared warm-start and pacing settings, bounded by worker ceiling."""
    initial_key = 'SENNMEM_INDEX_BUILD_INITIAL_CONCURRENCY'
    interval_key = 'SENNMEM_INDEX_BUILD_START_INTERVAL'
    initial = local_option(initial_key, '8', environ=environ, env_path=env_path)
    interval = local_option(interval_key, '0.25', environ=environ, env_path=env_path)
    if not isinstance(initial, str) or not initial.isdigit() or not 1 <= int(initial) <= 128:
        raise ValueError(initial_key + ' must be an integer from 1 to 128')
    try:
        interval = float(interval)
    except (ValueError, TypeError):
        raise ValueError(interval_key + ' must be between 0 and 60 seconds') from None
    if not 0 <= interval <= 60:
        raise ValueError(interval_key + ' must be between 0 and 60 seconds')
    return {'initial': min(workers, int(initial)), 'start_interval': interval}
