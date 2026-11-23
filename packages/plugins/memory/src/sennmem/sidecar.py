"""Safe schema checks and hot-journal recovery for program-owned sidecars.

A native/released SQLite file is never opened writable just to identify it.
Recovery requires a durable creation stamp bound to this exact file inode and
schema. Unknown files with a hot journal fail closed without any disk repair.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3

from .model_journal import atomic_json


def _schema_digest(expected):
    value = {table: sorted(columns) for table, columns in sorted(expected.items())}
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _stamp(path, expected):
    location = Path(path).resolve(strict=True)
    stat = location.stat()
    return {'format': 'sennmem-owned-sidecar-v1', 'path': str(location),
            'device': stat.st_dev, 'inode': stat.st_ino, 'schema_sha256': _schema_digest(expected)}


def _stamp_path(path):
    return Path(str(Path(path).resolve()) + '.sidecar.json')


def _check_schema(db, expected):
    tables = {row[0] for row in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
    if tables and tables != set(expected):
        raise ValueError('Sidecar target has a different SQLite schema; non-navigation SQLite schema is forbidden')
    for table in tables:
        if {row[1] for row in db.execute(f'PRAGMA table_info({table})')} != expected[table]:
            raise ValueError('Sidecar target has an incompatible SQLite schema')
    return tables


def validate_existing_sidecar(path, expected):
    path = Path(path)
    if not path.exists() or not path.stat().st_size:
        return
    try:
        with sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True) as db:
            _check_schema(db, expected)
        return
    except sqlite3.OperationalError as error:
        # Reading a hot rollback journal needs a write lock. Prove that this
        # very inode was previously constructed/validated as this sidecar;
        # an arbitrary path or matching filename is never sufficient.
        if (getattr(error, 'sqlite_errorcode', 0) & 255 != sqlite3.SQLITE_READONLY
                or not Path(str(path.resolve()) + '-journal').is_file()):
            raise
        try:
            saved = json.loads(_stamp_path(path).read_text())
        except (OSError, ValueError) as missing:
            raise ValueError('Hot journal belongs to an unproven sidecar; explicit known-file recovery required') from missing
        if saved != _stamp(path, expected):
            raise ValueError('Hot journal sidecar creation stamp/file identity mismatch') from error
        # mode=rw cannot create a replacement file. Only this stamped inode is
        # allowed to enter SQLite's own rollback recovery, followed by a fresh
        # exact schema check. Never delete or reinterpret a journal ourselves.
        with sqlite3.connect(path.resolve().as_uri() + '?mode=rw', uri=True) as db:
            if saved != _stamp(path, expected):
                raise ValueError('Sidecar changed before journal recovery')
            if _check_schema(db, expected) != set(expected):
                raise ValueError('Recovered sidecar lacks its exact expected schema')


def stamp_sidecar(path, expected):
    with sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True) as db:
        if _check_schema(db, expected) != set(expected):
            raise ValueError('Cannot stamp a sidecar without its complete expected schema')
    target, value = _stamp_path(path), _stamp(path, expected)
    try:
        if json.loads(target.read_text()) == value:
            return
    except (OSError, ValueError):
        pass
    atomic_json(target, value)
    directory = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
