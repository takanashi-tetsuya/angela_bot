"""Bounded immutable L2 adjacency shared by requests pinned to one version."""
from collections import OrderedDict
from dataclasses import dataclass
from types import MappingProxyType
from pathlib import Path
import threading
from uuid import uuid4
from weakref import WeakKeyDictionary


@dataclass(frozen=True)
class DiffusionGraph:
    concepts: object
    episodes: object
    associations: object
    adjacency: object
    episode_associations: object


_lock = threading.Lock()
_cache = OrderedDict()
_maximum_versions = 2
_source_tokens = WeakKeyDictionary()
_source_lock = threading.Lock()


def source_identity(store):
    """Local integer revisions are meaningful only within their actual source."""
    path = getattr(store, 'path', None)
    if path is not None and str(path) != ':memory:':
        try:
            path = Path(path).resolve(strict=True)
            stat = path.stat()
            wal = Path(str(path) + '-wal')
            wal_stat = wal.stat() if wal.exists() else None
            return ('file', str(path), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns,
                    stat.st_ctime_ns, None if wal_stat is None else (wal_stat.st_size, wal_stat.st_mtime_ns))
        except OSError:
            pass
    with _source_lock:
        if store not in _source_tokens:
            _source_tokens[store] = uuid4().hex
        return ('instance', _source_tokens[store])


def build_graph(store):
    concepts = {'concept:' + row.id: row for row in store.concepts()}
    episodes = {'episode:' + row.id: row for row in store.episodes()}
    adjacency = {key: [] for key in (*concepts, *episodes)}
    associations = {}
    by_episode = {}
    for row in store.associations():
        concept, episode = 'concept:' + row.concept_id, 'episode:' + row.episode_id
        if row.id in associations or concept not in concepts or episode not in episodes:
            raise ValueError('Invalid immutable diffusion adjacency')
        associations[row.id] = row
        by_episode.setdefault(row.episode_id, []).append(row)
        adjacency[concept].append((episode, row.id))
        adjacency[episode].append((concept, row.id))
    return DiffusionGraph(MappingProxyType(concepts), MappingProxyType(episodes),
                          MappingProxyType(associations),
                          MappingProxyType({key: tuple(sorted(value)) for key, value in adjacency.items()}),
                          MappingProxyType({key: tuple(value) for key, value in by_episode.items()}))


def get_graph(store, version):
    key = (source_identity(store), version)
    with _lock:
        if key not in _cache:
            _cache[key] = build_graph(store)
            while len(_cache) > _maximum_versions:
                _cache.popitem(last=False)
        _cache.move_to_end(key)
        return _cache[key]


class CachedStore:
    def __init__(self, base, graph, *, version=None, source_guard=None):
        self._base, self.diffusion_graph = base, graph
        self.graph_version = version
        self.source_guard = source_guard

    def assert_unchanged(self):
        if self.source_guard is not None:
            self.source_guard()

    def concepts(self):
        return tuple(self.diffusion_graph.concepts.values())

    def episodes(self):
        return tuple(self.diffusion_graph.episodes.values())

    def associations(self):
        return tuple(self.diffusion_graph.associations.values())

    def get_concept(self, identifier):
        return self.diffusion_graph.concepts['concept:' + identifier]

    def get_episode(self, identifier):
        return self.diffusion_graph.episodes['episode:' + identifier]

    def __getattr__(self, name):
        return getattr(self._base, name)
