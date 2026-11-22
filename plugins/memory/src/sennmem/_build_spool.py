"""Temporary, disk-backed JSON sequences for complete L1 build preflights.

Every packet is checked before any model call. The spool keeps that property
without retaining all repeated source prose in memory. Files are private and
are removed on normal completion and exceptions; they are not model journals.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from tempfile import TemporaryDirectory


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(',', ':'), allow_nan=False)


class JsonSpool:
    def __init__(self, values=(), *, sort_key=None):
        self._temporary = TemporaryDirectory(prefix='sennmem-l1-packets-')
        self._db = sqlite3.connect(self._temporary.name + '/packets.sqlite')
        self._db.execute('PRAGMA cache_size=-1024')
        self._db.execute('CREATE TABLE packets(position INTEGER PRIMARY KEY, sort_key TEXT, value TEXT NOT NULL)')
        self._count = 0
        self._sort_key = sort_key
        try:
            for value in values:
                self.append(value)
            self._db.commit()
        except BaseException:
            self.close()
            raise

    def append(self, value):
        self._db.execute('INSERT INTO packets VALUES(?,?,?)',
                         (self._count, self._sort_key(value) if self._sort_key else None, _encoded(value)))
        self._count += 1

    def __len__(self):
        return self._count

    def __iter__(self):
        order = 'sort_key,position' if self._sort_key else 'position'
        for row in self._db.execute('SELECT value FROM packets ORDER BY ' + order):
            yield json.loads(row[0])

    def array_sha256(self):
        """Identical to hashing canonical JSON of list(self), without that list."""
        result = hashlib.sha256(b'[')
        order = 'sort_key,position' if self._sort_key else 'position'
        for index, row in enumerate(self._db.execute('SELECT value FROM packets ORDER BY ' + order)):
            if index:
                result.update(b',')
            result.update(row[0].encode('utf-8'))
        result.update(b']')
        return result.hexdigest()

    def close(self):
        self._db.close()
        self._temporary.cleanup()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
