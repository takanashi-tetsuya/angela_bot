"""Fresh, disk-backed installation of native SQLite or complete releases."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import tempfile

from packages.plugins.memory.src.sennmem.publication import _rename_new
from packages.plugins.memory.src.sennmem.store import MemoryStore, _RECORDS


def _sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _independent_file(path):
    value = path.stat()
    if path.is_symlink() or not stat.S_ISREG(value.st_mode) or value.st_nlink != 1:
        raise ValueError('Snapshot sources cannot alias other libraries through links')
    if any(Path(str(path) + suffix).exists() or Path(str(path) + suffix).is_symlink()
           for suffix in ('-wal', '-shm', '-journal')):
        raise ValueError('Snapshot sources must have no active SQLite sidecars')


def _sqlite_ok(db):
    integrity = db.execute('PRAGMA integrity_check').fetchone()
    if (integrity is None or integrity[0] != 'ok'
            or db.execute('PRAGMA foreign_key_check').fetchone() is not None):
        raise ValueError('Invalid snapshot SQLite integrity or references')


def _native(path):
    # MemoryStore checks the exact schema without DDL on a version-1 store.
    # Keep only one record at a time, rather than exporting a whole graph or
    # creating additional in-memory SQLite copies.
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as source:
        if source.execute('PRAGMA user_version').fetchone()[0] != 1:
            raise ValueError('Snapshot requires the native version-1 schema')
    with MemoryStore(path) as store:
        _sqlite_ok(store._db)
        for table, record in _RECORDS.items():
            primary = {row[1]: row[5] for row in store._db.execute('PRAGMA table_info(' + table + ')')}
            if primary.get('id') != 1 or any(value for name, value in primary.items() if name != 'id'):
                raise ValueError('Native graph records require their unique primary IDs')
            for row in store._db.execute('SELECT * FROM ' + table):
                record(**dict(row))
        checks = (
            'SELECT 1 FROM associations a LEFT JOIN concepts c ON c.id=a.concept_id LEFT JOIN episodes e ON e.id=a.episode_id WHERE c.id IS NULL OR e.id IS NULL LIMIT 1',
            'SELECT 1 FROM exploration_edges e LEFT JOIN index_nodes s ON s.id=e.source_id LEFT JOIN index_nodes t ON t.id=e.target_id WHERE s.id IS NULL OR t.id IS NULL LIMIT 1',
            "SELECT 1 FROM hardlinks h LEFT JOIN index_nodes i ON i.id=h.abstract_id LEFT JOIN concepts c ON h.target_kind='concept' AND c.id=h.target_id LEFT JOIN episodes e ON h.target_kind='episode' AND e.id=h.target_id WHERE i.id IS NULL OR (h.target_kind='concept' AND c.id IS NULL) OR (h.target_kind='episode' AND e.id IS NULL) LIMIT 1",
        )
        if any(store._db.execute(query).fetchone() is not None for query in checks):
            raise ValueError('Snapshot contains missing graph targets')
        store._validate_index_structure()
        return store.statistics()


_CATALOG_COLUMNS = {
    'blocks': {'block', 'metadata_json', 'hashes_json'},
    'row_ids': {'block', 'table_name', 'original_id', 'global_id'},
    'concepts': {'id', 'block', 'proposal_id', 'native_id'},
    'entities': {'id', 'name', 'first_block', 'first_concept'},
    'names': {'name', 'entity_id'},
    'entity_members': {'concept_id', 'entity_id'},
}


def _catalog(stage, manifest):
    with closing(sqlite3.connect((stage / 'catalog.sqlite').as_uri() + '?mode=ro', uri=True)) as db:
        _sqlite_ok(db)
        version = db.execute('PRAGMA user_version').fetchone()[0]
        if version not in (1, 2) or manifest.get('catalog_version') != version:
            raise ValueError('Unsupported release catalog version')
        columns = dict(_CATALOG_COLUMNS)
        if version == 2:
            columns['source_l1_rows'] = {'block', 'table_name', 'original_id', 'source_json'}
        actual = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        if actual != set(columns):
            raise ValueError('Unexpected release catalog tables')
        for table, expected in columns.items():
            if {row[1] for row in db.execute('PRAGMA table_info(' + table + ')')} != expected:
                raise ValueError('Unexpected release catalog columns')
        unique = {'blocks': ('block',), 'concepts': ('id', 'block,proposal_id'),
                  'entities': ('id',), 'names': ('name',), 'entity_members': ('concept_id',),
                  'row_ids': ('block,table_name,original_id', 'table_name,global_id')}
        if version == 2:
            unique['source_l1_rows'] = ('block,table_name,original_id',)
        for table, keys in unique.items():
            if any(db.execute('SELECT 1 FROM ' + table + ' GROUP BY ' + key +
                              ' HAVING count(*)>1 LIMIT 1').fetchone() for key in keys):
                raise ValueError('Duplicate release catalog provenance identities')
        db.execute('ATTACH DATABASE ? AS memory', ((stage / 'memory.sqlite').as_uri() + '?mode=ro',))
        placeholders = ','.join('?' for _ in _RECORDS)
        if db.execute('SELECT 1 FROM row_ids WHERE table_name NOT IN (' + placeholders + ') LIMIT 1', tuple(_RECORDS)).fetchone():
            raise ValueError('Unknown release provenance table')
        for table in _RECORDS:
            if db.execute('SELECT 1 FROM row_ids r LEFT JOIN memory.' + table +
                    ' n ON n.id=r.global_id WHERE r.table_name=? AND n.id IS NULL LIMIT 1', (table,)).fetchone():
                raise ValueError('Release provenance references an absent graph record')
        for table in ('episodes', 'concepts', 'associations'):
            if db.execute('SELECT 1 FROM memory.' + table + ' n LEFT JOIN row_ids r ON r.global_id=n.id AND r.table_name=? WHERE r.global_id IS NULL LIMIT 1', (table,)).fetchone():
                raise ValueError('Release is missing source provenance')
        if db.execute("SELECT 1 FROM concepts c LEFT JOIN row_ids r ON r.table_name='concepts' AND r.global_id=c.id AND r.block=c.block AND r.original_id=c.native_id WHERE r.global_id IS NULL LIMIT 1").fetchone():
            raise ValueError('Catalog concept mapping has no matching native source')
        for metadata, hashes in db.execute('SELECT metadata_json, hashes_json FROM blocks'):
            if not isinstance(json.loads(metadata), dict) or not isinstance(json.loads(hashes), dict):
                raise ValueError('Invalid release source metadata')
        references = (
            'SELECT 1 FROM row_ids r LEFT JOIN blocks b ON b.block=r.block WHERE b.block IS NULL LIMIT 1',
            'SELECT 1 FROM concepts c LEFT JOIN blocks b ON b.block=c.block WHERE b.block IS NULL LIMIT 1',
            'SELECT 1 FROM names n LEFT JOIN entities e ON e.id=n.entity_id WHERE e.id IS NULL LIMIT 1',
            'SELECT 1 FROM entity_members m LEFT JOIN concepts c ON c.id=m.concept_id LEFT JOIN entities e ON e.id=m.entity_id WHERE c.id IS NULL OR e.id IS NULL LIMIT 1',
            'SELECT 1 FROM entities e LEFT JOIN concepts c ON c.block=e.first_block AND c.proposal_id=e.first_concept WHERE c.id IS NULL LIMIT 1',
        )
        if any(db.execute(query).fetchone() is not None for query in references):
            raise ValueError('Release catalog contains incomplete provenance references')
        included = manifest.get('coverage', {}).get('included_blocks')
        blocks = {row[0] for row in db.execute('SELECT block FROM blocks')}
        if (not isinstance(included, list) or any(not isinstance(item, str) for item in included)
                or len(included) != len(set(included))
                or set(included) != blocks):
            raise ValueError('Release block coverage does not match its catalog')
        if manifest.get('entities') != db.execute('SELECT count(*) FROM entities').fetchone()[0]:
            raise ValueError('Release entity count mismatch')
        if manifest.get('entity_members') != db.execute('SELECT count(*) FROM entity_members').fetchone()[0]:
            raise ValueError('Release entity membership count mismatch')


def install_snapshot(source, target):
    """Copy source read-only into a fresh destination; never replace it."""
    source, target = Path(source).resolve(strict=True), Path(target).absolute()
    if target.exists() or target.is_symlink():
        raise ValueError('Snapshot destination must be fresh')
    if target == source or target.is_relative_to(source):
        raise ValueError('Snapshot destination must be outside its source')
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.snapshot-', dir=target.parent) as temporary:
        if source.is_dir():
            stage = Path(temporary) / 'release'
            stage.mkdir(mode=0o700)
            manifest_path = source / 'manifest.json'
            _independent_file(manifest_path)
            if manifest_path.is_symlink() or manifest_path.stat().st_size > 8 * 1024 * 1024:
                raise ValueError('Invalid release manifest')
            raw = manifest_path.read_bytes()
            manifest = json.loads(raw)
            if not isinstance(manifest, dict):
                raise ValueError('Invalid release manifest object')
            declared = manifest.get('files')
            if (manifest.get('release_version') != 1 or not isinstance(declared, dict)
                    or not {'memory.sqlite', 'catalog.sqlite'} <= set(declared)
                    or set(declared) - {'memory.sqlite', 'catalog.sqlite'}):
                raise ValueError('Unsupported complete release manifest')
            for name, expected in declared.items():
                file = source / name
                if (file.is_symlink() or not file.is_file() or not isinstance(expected, str)
                        or len(expected) != 64 or any(c not in '0123456789abcdef' for c in expected)):
                    raise ValueError('Invalid declared release file')
                _independent_file(file)
                shutil.copyfile(file, stage / name)
                os.chmod(stage / name, 0o600)
                if _sha(stage / name) != expected:
                    raise ValueError('Release file hash mismatch')
            if manifest_path.read_bytes() != raw:
                raise ValueError('Source release manifest changed during installation')
            (stage / 'manifest.json').write_bytes(raw)
            os.chmod(stage / 'manifest.json', 0o600)
            if _native(stage / 'memory.sqlite') != manifest.get('counts'):
                raise ValueError('Release native record counts mismatch')
            _catalog(stage, manifest)
            _rename_new(stage, target)
            return {'format': 'release', 'files': ['manifest.json', *declared]}
        if not source.is_file():
            raise ValueError('Snapshot source must be a native SQLite file or release directory')
        _independent_file(source)
        stage = Path(temporary) / 'memory.sqlite'
        with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as original:
            with closing(sqlite3.connect(stage)) as destination:
                original.backup(destination)
        _native(stage)
        os.chmod(stage, 0o600)
        _rename_new(stage, target)
        return {'format': 'native_sqlite', 'files': [target.name]}
