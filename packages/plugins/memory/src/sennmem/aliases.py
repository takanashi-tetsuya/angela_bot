"""Existing catalog names as L1 access metadata, without synthesizing aliases."""
from collections import OrderedDict, defaultdict
from pathlib import Path
import threading
from uuid import uuid4

from .graph_cache import source_identity


_lock = threading.Lock()
_cache = OrderedDict()


class AliasView:
    def __init__(self, base, catalog, *, source_version, allowed_scopes=None, cache_published_nodes=False,
                 published_pq16_base=None):
        if allowed_scopes is not None and (cache_published_nodes or published_pq16_base is not None):
            raise ValueError('A restricted alias view cannot use an unrestricted published index')
        self.cache_published_nodes = cache_published_nodes
        self.published_pq16_base = published_pq16_base
        self._base, self._catalog = base, catalog
        self._restricted = allowed_scopes is not None
        self._local_aliases = None
        catalog_identity = None
        if catalog is not None:
            files = []
            for _, name, filename in catalog.execute('PRAGMA database_list'):
                if filename:
                    path = Path(filename).resolve(strict=True)
                    stat = path.stat()
                    files.append((name, str(path), stat.st_dev, stat.st_ino, stat.st_size,
                                  stat.st_mtime_ns, stat.st_ctime_ns))
            # In-memory catalogs have no immutable path identity. Keep them
            # local to this view instead of sharing a revision-number cache.
            catalog_identity = tuple(files) if files else ('private-catalog', uuid4().hex)
        self._key = (source_version, source_identity(base), catalog_identity,
                     str(getattr(base, 'version', 'base')),
                     getattr(base, 'content_digest', None),
                     None if allowed_scopes is None else tuple(sorted(allowed_scopes)))

    def index_aliases(self):
        if self._catalog is None:
            return {}
        if not self.cache_published_nodes:
            if self._local_aliases is None:
                self._local_aliases = self._read_aliases()
            return dict(self._local_aliases)
        with _lock:
            if self._key not in _cache:
                _cache[self._key] = self._read_aliases()
                while len(_cache) > 8:
                    _cache.popitem(last=False)
            _cache.move_to_end(self._key)
            return dict(_cache[self._key])

    def _read_aliases(self):
        nodes = {row.id: row for row in self._base.index_nodes()}
        owners = defaultdict(set)
        for link in self._base.hardlinks():
            if link.target_kind == 'concept' and nodes[link.abstract_id].kind == 'person':
                owners[link.target_id].add(link.abstract_id)
        result = defaultdict(set)
        if self._restricted:
            # A catalog identity group can bridge blocks. Use only visible
            # literal Concept names in a restricted request.
            for concept in self._base.concepts():
                for identifier in owners.get(concept.id, ()):
                    result[identifier].add(concept.name)
        else:
            tables = {row[0] for row in self._catalog.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if {'names', 'entity_members'} <= tables:
                for name, concept in self._catalog.execute(
                        'SELECT n.name,m.concept_id FROM names n JOIN entity_members m USING(entity_id)'):
                    for identifier in owners.get(concept, ()):
                        result[identifier].add(name)
        return {key: tuple(sorted(value)) for key, value in result.items()}

    def __getattr__(self, name):
        return getattr(self._base, name)
