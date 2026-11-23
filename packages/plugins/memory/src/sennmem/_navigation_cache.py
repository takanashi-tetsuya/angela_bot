"""Bounded, process-local sharing of immutable L1 records, never L2 stores.

The byte bound estimates retained Python objects, not process RSS. An oversized
payload is returned to its current readers but is not retained by the LRU.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass, fields, is_dataclass
from pathlib import Path
from threading import Event, Lock
from types import MappingProxyType
import sys

from .types import ExplorationEdge, HardLink


def file_signature(path):
    """Include rollback/WAL changes and ctime even if size/mtime are restored."""
    location = Path(path).resolve(strict=True)
    result = []
    for candidate in (location, Path(str(location) + '-wal'), Path(str(location) + '-journal')):
        try:
            stat = candidate.stat()
        except FileNotFoundError:
            result.append(None)
        else:
            result.append((stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
    return tuple(result)


def _freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    return value


def thaw(value):
    if isinstance(value, Mapping):
        return {key: thaw(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [thaw(item) for item in value]
    return value


def _estimated_bytes(value, seen=None):
    seen = set() if seen is None else seen
    if id(value) in seen:
        return 0
    seen.add(id(value))
    size = sys.getsizeof(value)
    if isinstance(value, Mapping):
        # A proxy retains a dictionary which sys.getsizeof(proxy) omits.
        if isinstance(value, MappingProxyType):
            size += sys.getsizeof(dict(value))
        size += sum(_estimated_bytes(key, seen) + _estimated_bytes(item, seen)
                    for key, item in value.items())
    elif isinstance(value, tuple):
        size += sum(_estimated_bytes(item, seen) for item in value)
    elif is_dataclass(value):
        size += sys.getsizeof(value.__dict__)
        size += sum(_estimated_bytes(getattr(value, field.name), seen) for field in fields(value))
    return size


@dataclass(frozen=True)
class NavigationPayload:
    nodes: tuple
    edges: tuple
    links: tuple
    history: tuple
    node_by_id: Mapping
    edge_by_id: Mapping
    links_by_abstract: Mapping
    estimated_bytes: int

    @classmethod
    def create(cls, document, history, *, node_factory):
        nodes = tuple(node_factory(row) for row in document['index_nodes'])
        edges = tuple(ExplorationEdge(**row) for row in document['exploration_edges'])
        links = tuple(HardLink(**row) for row in document['hardlinks'])
        by_abstract = {}
        for link in links:
            by_abstract.setdefault(link.abstract_id, []).append(link)
        values = (nodes, edges, links, _freeze(history),
                  MappingProxyType({node.id: node for node in nodes}),
                  MappingProxyType({edge.id: edge for edge in edges}),
                  MappingProxyType({key: tuple(rows) for key, rows in by_abstract.items()}))
        return cls(*values, _estimated_bytes(values))


class _Flight:
    def __init__(self):
        self.done = Event()
        self.result = self.error = None


class NavigationCache:
    def __init__(self, *, max_versions=4, max_bytes=64 * 1024 ** 2):
        if type(max_versions) is not int or max_versions < 1 or type(max_bytes) is not int or max_bytes < 1:
            raise ValueError('Navigation cache bounds must be positive integers')
        self.max_versions, self.max_bytes = max_versions, max_bytes
        self._lock, self._entries, self._flights = Lock(), OrderedDict(), {}
        self._bytes = self._hits = self._loads = self._shared = self._oversized = 0

    def get_or_load(self, key, signature, loader, *, checkpoint=None):
        if checkpoint is not None:
            checkpoint()
        flight_key = key, signature
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                if entry[0] == signature:
                    self._hits += 1
                    self._entries.move_to_end(key)
                    return entry[1], 'hit'
                self._bytes -= self._entries.pop(key)[1].estimated_bytes
            flight = self._flights.get(flight_key)
            owner = flight is None
            if owner:
                flight = self._flights[flight_key] = _Flight()
            else:
                self._shared += 1
        if not owner:
            if checkpoint is None:
                flight.done.wait()
            else:
                # A cancelled reader owns only its wait. Its exception must
                # never become the shared loader's outcome for other readers.
                while True:
                    checkpoint()
                    if flight.done.wait(.05):
                        break
                checkpoint()
            if flight.error is not None:
                raise flight.error
            payload, status = flight.result
            return payload, 'shared_load' if status == 'loaded' else status
        try:
            payload = loader()
            with self._lock:
                self._loads += 1
                if payload.estimated_bytes > self.max_bytes:
                    self._oversized += 1
                    status = 'bypassed_oversize'
                else:
                    # Another signature of this key may have loaded meanwhile.
                    previous = self._entries.pop(key, None)
                    if previous is not None:
                        self._bytes -= previous[1].estimated_bytes
                    self._entries[key] = signature, payload
                    self._bytes += payload.estimated_bytes
                    while len(self._entries) > self.max_versions or self._bytes > self.max_bytes:
                        _, removed = self._entries.popitem(last=False)
                        self._bytes -= removed[1].estimated_bytes
                    status = 'loaded'
                flight.result = payload, status
        except BaseException as error:
            flight.error = error
            raise
        finally:
            with self._lock:
                self._flights.pop(flight_key, None)
                flight.done.set()
        if checkpoint is not None:
            checkpoint()
        return payload, status

    def invalidate(self, repository_id):
        with self._lock:
            for key in list(self._entries):
                if key[0] == repository_id:
                    self._bytes -= self._entries.pop(key)[1].estimated_bytes

    def info(self):
        with self._lock:
            return {'versions': len(self._entries), 'estimated_bytes': self._bytes,
                    'max_versions': self.max_versions, 'max_bytes': self.max_bytes,
                    'hits': self._hits, 'loads': self._loads, 'shared_loads': self._shared,
                    'bypassed_oversize': self._oversized, 'loading': len(self._flights)}


NAVIGATION_CACHE = NavigationCache()
