"""Trusted memory-library routing, separate from in-graph source scopes.

An authenticated host supplies the principal. Questions and model output can
only narrow knowledge-base selection; they never supply storage paths or ACLs.
Each binding is opened as its own two-layer memory, without cross-library edges.
"""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re
import stat
import tomllib


_PLATFORM = re.compile(r'[a-z0-9_-]{1,40}\Z')
_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z')


def _path(value):
    if not isinstance(value, (str, Path)) or not str(value).strip():
        raise ValueError('Memory storage requires a nonempty path')
    return Path(value).expanduser().absolute()


def _scopes(value):
    if value is None:
        return None
    if (not isinstance(value, tuple) or len(value) > 256
            or any(not isinstance(item, str) or (item and not item.strip()) or len(item) > 256 for item in value)
            or len(set(value)) != len(value)):
        raise ValueError('allowed_scopes must be a bounded unique tuple or None')
    return value


@dataclass(frozen=True)
class MemoryPrincipal:
    platform: str
    user_id: str

    def __post_init__(self):
        if not isinstance(self.platform, str) or not _PLATFORM.fullmatch(self.platform):
            raise ValueError('A canonical platform identifier is required')
        if (not isinstance(self.user_id, str) or not self.user_id.strip()
                or len(self.platform) + 1 + len(self.user_id.strip()) > 256 or not self.user_id.isprintable()):
            raise ValueError('A stable platform user identifier is required')
        object.__setattr__(self, 'user_id', self.user_id.strip())

    @property
    def key(self):
        return self.platform + ':' + self.user_id

    @property
    def storage_key(self):
        # Preserve existing Aevnema private-library locations. The native ID is
        # opaque; path punctuation never becomes directory traversal.
        readable = re.sub(r'[^0-9A-Za-z_-]+', '_', self.user_id).strip('_')[:48] or 'user'
        return readable + '-' + sha256(self.key.encode()).hexdigest()[:12]


@dataclass(frozen=True)
class KnowledgeBase:
    id: str
    path: Path
    readers: tuple[str, ...] = ('*',)
    default: bool = True
    allowed_scopes: tuple[str, ...] | None = None

    def __post_init__(self):
        if not isinstance(self.id, str) or not _NAME.fullmatch(self.id):
            raise ValueError('Knowledge-base id must be an opaque name, not a path')
        object.__setattr__(self, 'path', _path(self.path))
        if (not isinstance(self.readers, tuple) or len(self.readers) > 1024
                or any(not isinstance(item, str) or not item for item in self.readers)
                or len(set(self.readers)) != len(self.readers)):
            raise ValueError('Knowledge-base readers must be unique trusted principal keys')
        for item in self.readers:
            if item == '*':
                continue
            platform, separator, identifier = item.partition(':')
            if not separator or MemoryPrincipal(platform, identifier).key != item:
                raise ValueError('A reader must be * or an exact platform:user identifier')
        if type(self.default) is not bool:
            raise ValueError('Knowledge-base default must be boolean')
        _scopes(self.allowed_scopes)

    def permits(self, principal):
        return '*' in self.readers or principal.key in self.readers


@dataclass(frozen=True)
class DomainBinding:
    key: str
    kind: str
    name: str
    path: Path
    owner_key: str | None = None
    allowed_scopes: tuple[str, ...] | None = None

    @property
    def state_namespace(self):
        # A configured publication pointer is stable across immutable releases.
        # Runtime navigation/model cache keys additionally bind pinned versions.
        value = [self.kind, self.key, self.name, str(self.path), self.owner_key]
        return sha256(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()

    @property
    def policy_namespace(self):
        # Narrower source grants must not drain an older, broader issue queue.
        # Person separation keeps state_namespace across policy/release changes.
        value = ['source-policy-v1', self.state_namespace, self.allowed_scopes]
        return sha256(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


@dataclass(frozen=True)
class MemoryDomains:
    user_database_dir: Path
    common_database_path: Path
    knowledge_bases: tuple[KnowledgeBase, ...] = ()

    def __post_init__(self):
        object.__setattr__(self, 'user_database_dir', _path(self.user_database_dir).resolve())
        object.__setattr__(self, 'common_database_path', _path(self.common_database_path))
        if (not isinstance(self.knowledge_bases, tuple) or len(self.knowledge_bases) > 64
                or any(not isinstance(item, KnowledgeBase) for item in self.knowledge_bases)
                or len({item.id for item in self.knowledge_bases}) != len(self.knowledge_bases)):
            raise ValueError('Configure at most 64 uniquely named knowledge bases')

    def _shared(self):
        return (DomainBinding('public', 'common', 'common', self.common_database_path), *(
            DomainBinding('knowledge' if kb.id == 'default' else 'knowledge:' + kb.id,
                          'knowledge', kb.id, kb.path, allowed_scopes=kb.allowed_scopes)
            for kb in self.knowledge_bases))

    def _private(self, principal):
        return DomainBinding('user', 'private', 'private',
            self.user_database_dir / principal.platform / principal.storage_key / 'memory.sqlite', principal.key)

    def select(self, principal, *, knowledge_bases=None, include_private=True,
               include_common=True, include_knowledge=True):
        if not isinstance(principal, MemoryPrincipal):
            raise TypeError('Selection requires the host-authenticated MemoryPrincipal')
        if any(type(value) is not bool for value in (include_private, include_common, include_knowledge)):
            raise ValueError('Domain inclusion flags must be boolean')
        by_name = {kb.id: kb for kb in self.knowledge_bases}
        if knowledge_bases is None:
            selected = tuple(kb.id for kb in self.knowledge_bases if kb.default and kb.permits(principal))
        else:
            if (not isinstance(knowledge_bases, tuple) or len(knowledge_bases) > 64
                    or any(not isinstance(name, str) for name in knowledge_bases)
                    or len(set(knowledge_bases)) != len(knowledge_bases)):
                raise ValueError('knowledge_bases must be a bounded unique tuple or None')
            # Resolve every requested name before returning any usable binding.
            # Unknown and unauthorized identifiers have the same public error.
            if any(name not in by_name or not by_name[name].permits(principal) for name in knowledge_bases):
                raise PermissionError('One or more requested knowledge bases are unavailable')
            selected = knowledge_bases
        shared = {binding.name: binding for binding in self._shared() if binding.kind == 'knowledge'}
        result = [shared[name] for name in selected] if include_knowledge else []
        if include_common:
            result.append(self._shared()[0])
        if include_private:
            result.append(self._private(principal))
        return tuple(result)

    @staticmethod
    def _files(path):
        def sqlite_files(database):
            result = []
            for file in (database, *(Path(str(database) + suffix) for suffix in ('-wal', '-shm', '-journal'))):
                if file.is_symlink():
                    raise ValueError('Memory data and SQLite sidecars cannot alias another library')
                if file.exists():
                    result.append(file)
            return result
        if path.is_dir():
            result = []
            for name in ('memory.sqlite', 'catalog.sqlite', 'manifest.json'):
                child = path / name
                if child.is_symlink():
                    raise ValueError('Release files cannot alias another memory library')
                if name.endswith('.sqlite'):
                    result.extend(sqlite_files(child))
                elif child.exists():
                    result.append(child)
            return result
        return sqlite_files(path)

    @staticmethod
    def _file_identity(path):
        value = path.stat()
        if not stat.S_ISREG(value.st_mode) or value.st_nlink != 1:
            raise ValueError('Memory data files must be independent regular files without hardlinks')
        return value.st_dev, value.st_ino

    def validate_layout(self):
        """Cheap path/inode checks, without loading graphs or any source prose."""
        paths, files = [], set()
        for binding in self._shared():
            path = binding.path.resolve()
            private = self.user_database_dir
            if path.is_relative_to(private) or private.is_relative_to(path):
                raise ValueError('Shared memory libraries must be isolated from private storage')
            if any(path.is_relative_to(other) or other.is_relative_to(path) for other in paths):
                raise ValueError('Memory libraries must not overlap or resolve to the same storage')
            paths.append(path)
            for file in self._files(path):
                identity = self._file_identity(file)
                if identity in files:
                    raise ValueError('Memory libraries cannot share physical data files')
                files.add(identity)
        return tuple(paths)

    def pin(self, binding):
        if not isinstance(binding, DomainBinding):
            raise TypeError('A registered memory binding is required')
        if binding.kind == 'private':
            if not isinstance(binding.owner_key, str) or ':' not in binding.owner_key:
                raise ValueError('Private binding requires its exact owner')
            principal = MemoryPrincipal(*binding.owner_key.split(':', 1))
            if binding != self._private(principal):
                raise ValueError('Private binding does not match its registered owner storage')
        elif binding not in self._shared():
            raise ValueError('Binding is not registered in these memory domains')
        shared_paths = self.validate_layout()
        # Use the version resolved and checked in that layout pass. Resolving
        # the publication pointer again here could follow a concurrent swap.
        pinned = (binding.path.resolve() if binding.kind == 'private' else
                  shared_paths[self._shared().index(binding)])
        if binding.kind == 'private':
            if pinned != binding.path or not pinned.is_relative_to(self.user_database_dir):
                raise ValueError('Private memory path cannot alias another user or domain')
            for file in self._files(pinned):
                self._file_identity(file)
        return pinned

    @classmethod
    def from_toml(cls, path, *, root=None):
        """Read nonsecret library configuration; paths are relative to its file."""
        path = Path(path).expanduser().resolve(strict=True)
        value = tomllib.loads(path.read_text(encoding='utf-8'))
        if (set(value) - {'version', 'storage', 'knowledge_base'}
                or type(value.get('version')) is not int or value.get('version') != 1):
            raise ValueError('Unsupported memory domains configuration')
        storage = value.get('storage')
        if (not isinstance(storage, dict)
                or set(storage) != {'user_database_dir', 'common_database_path'}):
            raise ValueError('Configure private and common memory storage explicitly')
        base = Path(root).expanduser().resolve() if root is not None else path.parent
        def resolve(item):
            result = _path(item)
            original = Path(item).expanduser()
            return result if original.is_absolute() else (base / original).absolute()
        rows = value.get('knowledge_base', [])
        if not isinstance(rows, list):
            raise ValueError('knowledge_base must be an array of named libraries')
        knowledge = []
        for row in rows:
            if (not isinstance(row, dict) or not {'id', 'path'} <= set(row)
                    or set(row) - {'id', 'path', 'readers', 'default', 'allowed_scopes'}):
                raise ValueError('Unknown or missing knowledge-base settings')
            if not isinstance(row.get('readers', ['*']), list):
                raise ValueError('readers must be an array of principal keys')
            scopes = row.get('allowed_scopes')
            if scopes is not None and not isinstance(scopes, list):
                raise ValueError('allowed_scopes must be an array')
            knowledge.append(KnowledgeBase(row['id'], resolve(row['path']), tuple(row.get('readers', ['*'])),
                                          row.get('default', True), tuple(scopes) if scopes is not None else None))
        result = cls(resolve(storage['user_database_dir']), resolve(storage['common_database_path']), tuple(knowledge))
        result.validate_layout()
        return result
