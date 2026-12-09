"""Source-bound events and revisable conversational knowledge in one authorized audience.

The adapter authenticates the audience before creating a handle. Every query binds that
scope, including erasure and reminder delivery. Event time is distinct from report time.
Claims are supplied by the interpreter and must quote the same user's source event.
"""
from __future__ import annotations

from bisect import bisect_right
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import unicodedata
from uuid import uuid4

from .preference_evidence import supports_self_interest


KINDS = frozenset({'preference', 'hypothesis', 'boundary', 'appointment', 'cancel', 'retract'})
ROLES = frozenset({'user', 'assistant', 'document', 'system'})
MAX_CONTACT_TOPIC = 180  # same limit as the chatbot's explicit appointment topic


def _label(text):
    return ' '.join(unicodedata.normalize('NFKC', text).casefold().split())


def _fragments(label):
    """Complete Latin words and contiguous CJK names. Used only on bounded topic labels."""
    def word_char(c):
        return c.isascii() and (c.isalnum() or c == '_')
    cuts = [i for i in range(len(label)+1) if i in (0,len(label))
            or not (word_char(label[i-1]) and word_char(label[i]))]
    return {label[i:j] for p,i in enumerate(cuts) for j in cuts[p+1:] if label[i:j].strip()==label[i:j]}


def _overlaps(a, b):
    if '*' in (a,b) or a == b:
        return True
    shorter, longer = sorted((a,b), key=len)
    if shorter not in longer:
        return False
    word = r'[a-z0-9_]'
    left = r'(?<![a-z0-9_])' if re.fullmatch(word, shorter[0]) else ''
    right = r'(?![a-z0-9_])' if re.fullmatch(word, shorter[-1]) else ''
    return bool(re.search(left + re.escape(shorter) + right, longer))


def _text(value, name):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{name} must be nonblank text')
    return value


def _timestamp(value):
    dt = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(dt, datetime) or dt.utcoffset() is None:
        raise ValueError('expected a timezone-aware timestamp')
    return dt.astimezone(timezone.utc).isoformat(timespec='microseconds')


def _day(value):
    if value is None:
        return None
    day = date.fromisoformat(value) if isinstance(value, str) else value
    if type(day) is not date:
        raise ValueError('event_on must be a calendar date')
    return day.isoformat()


def _digest(*parts):
    data = json.dumps(parts, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    return sha256(data.encode('utf-8')).hexdigest()


@dataclass(frozen=True)
class Event:
    source_id: str
    role: str
    speaker: str
    recorded_at: str | datetime
    text: str
    event_on: str | date | None = None
    subject: str = ''
    topic: str = ''
    reported_on: str | None = None


@dataclass(frozen=True)
class Claim:
    kind: str
    key: str
    value: str
    quote: str
    due_at: str | datetime | None = None
    deliver_at: str | datetime | None = None


_SCHEMA = """
CREATE TABLE IF NOT EXISTS dialog_metadata (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS dialog_event (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, source_id TEXT NOT NULL,
    role TEXT NOT NULL, speaker TEXT NOT NULL, recorded_at TEXT NOT NULL, text TEXT NOT NULL,
    event_on TEXT, subject TEXT NOT NULL, topic TEXT NOT NULL, reported_on TEXT, signature TEXT NOT NULL,
    UNIQUE(scope, source_id));
CREATE INDEX IF NOT EXISTS dialog_chronology ON dialog_event(scope, recorded_at, seq);
CREATE TABLE IF NOT EXISTS dialog_recall_access (
    event_seq INTEGER PRIMARY KEY REFERENCES dialog_event(seq) ON DELETE CASCADE,
    last_recalled_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS dialog_clarification (
    reply_seq INTEGER PRIMARY KEY REFERENCES dialog_event(seq) ON DELETE CASCADE,
    anchor_seq INTEGER NOT NULL REFERENCES dialog_event(seq) ON DELETE CASCADE);
CREATE INDEX IF NOT EXISTS dialog_clarification_anchor ON dialog_clarification(anchor_seq,reply_seq);
CREATE TABLE IF NOT EXISTS dialog_clarifying_prompt (
    anchor_seq INTEGER PRIMARY KEY REFERENCES dialog_event(seq) ON DELETE CASCADE,
    prompt_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS dialog_claim (
    event_seq INTEGER NOT NULL REFERENCES dialog_event(seq) ON DELETE CASCADE,
    kind TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL, quote TEXT NOT NULL,
    due_at TEXT, deliver_at TEXT, consumed_at TEXT, retired_at TEXT, PRIMARY KEY (event_seq, kind, key));
CREATE INDEX IF NOT EXISTS dialog_claim_subject ON dialog_claim(kind, key, event_seq);
CREATE TABLE IF NOT EXISTS dialog_erased_source (
    scope TEXT NOT NULL, identifier_hash TEXT NOT NULL, PRIMARY KEY(scope, identifier_hash));
CREATE TABLE IF NOT EXISTS dialog_erased_revision (
    scope TEXT NOT NULL, series_hash TEXT NOT NULL, recorded_at TEXT NOT NULL, seq INTEGER NOT NULL,
    PRIMARY KEY(scope, series_hash, recorded_at, seq));
"""

_CLAIM_COLUMNS = ('e.seq,e.source_id,e.role,e.speaker,e.recorded_at,e.reported_on,e.event_on,e.subject,e.topic,'
                  'c.kind,c.key,c.value,c.quote,c.due_at,c.deliver_at,c.consumed_at,c.retired_at')
_SUPPORTED = (" AND (c.kind!='preference' OR substr(c.key,1,9)!='interest:' "
              "OR supported_interest(e.text,c.value))")


def _claim_record(row):
    record = dict(row)
    if record['kind'] == 'appointment':
        end = datetime.fromisoformat(record['deliver_at']) + timedelta(hours=2)
        record['expires_at'] = _timestamp(end)
    return record


def _snapshot(read):
    """Bind multi-query reads to one database revision, including reads during a write."""
    @wraps(read)
    def consistent(self, *args, **kwargs):
        with self.read_snapshot():
            return read(self, *args, **kwargs)
    return consistent


class DialogMemory:
    def __init__(self, path: str | Path, scope: str):
        self.scope = _text(scope, 'scope')
        if str(path) != ':memory:':
            path = Path(path)
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            try:
                mode = os.fstat(fd).st_mode
                if not stat.S_ISREG(mode) or mode & 0o077:
                    raise ValueError('dialog memory requires a private regular database file')
            finally:
                os.close(fd)
        self._db = sqlite3.connect(path, timeout=10)
        self._read_cache = None
        self._db.row_factory = sqlite3.Row
        self._db.create_function("supported_interest", 2, supports_self_interest, deterministic=True)
        try:
            self._db.execute('PRAGMA foreign_keys=ON')
            self._db.execute('PRAGMA secure_delete=ON')
            tables = {r[0] for r in self._db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if tables and 'dialog_metadata' not in tables:
                raise ValueError('not a dialog memory database')
            if 'dialog_metadata' in tables:
                meta = dict(self._db.execute('SELECT name,value FROM dialog_metadata'))
                if meta.get('version') == '6':
                    self.storage_identity = meta['identity']
                    return
                if meta and meta.get('version') not in {'1','2','3','4','5','6'}:
                    raise ValueError('unsupported dialog memory version')
            self._db.executescript(_SCHEMA)
            with self._db:
                self._db.execute('BEGIN IMMEDIATE')
                cols = {r['name'] for r in self._db.execute('PRAGMA table_info(dialog_event)')}
                if 'reported_on' not in cols:
                    # Early stores retained the instant in UTC but not the original
                    # local calendar date. Only a matching replay can restore it.
                    self._db.execute('ALTER TABLE dialog_event ADD COLUMN reported_on TEXT')
                claim_cols = {r['name'] for r in self._db.execute('PRAGMA table_info(dialog_claim)')}
                if 'retired_at' not in claim_cols:
                    self._db.execute('ALTER TABLE dialog_claim ADD COLUMN retired_at TEXT')
                if 'deliver_at' not in claim_cols:
                    self._db.execute('ALTER TABLE dialog_claim ADD COLUMN deliver_at TEXT')
                    self._db.execute("UPDATE dialog_claim SET deliver_at=due_at WHERE kind='appointment'")
                self._db.execute('INSERT OR IGNORE INTO dialog_metadata VALUES (?,?)', ('version', '1'))
                self._db.execute('INSERT OR IGNORE INTO dialog_metadata VALUES (?,?)', ('identity', str(uuid4())))
                meta = dict(self._db.execute('SELECT name,value FROM dialog_metadata'))
                if meta.get('version') not in {'1','2','3','4','5','6'}:
                    raise ValueError('unsupported dialog memory version')
                self._db.execute("UPDATE dialog_metadata SET value='6' WHERE name='version' AND value != '6'")
                self.storage_identity = meta['identity']
        except BaseException:
            self._db.close()
            raise

    def close(self):
        self._db.close()

    @contextmanager
    def read_snapshot(self):
        """Resolve originals, current claims and erasures at one SQLite revision."""
        if self._db.in_transaction:
            yield self
        else:
            self._read_cache = {}
            try:
                with self._db:
                    self._db.execute('BEGIN')
                    yield self
            finally:
                self._read_cache = None

    def write(self, event: Event, claims=(), *, clarification_of=None, clarifying_prompt_id=None,
              bind_interest_denials=False) -> bool:
        """Atomically record an event plus its attributed claims. Identical retries are inert."""
        if not isinstance(event, Event) or event.role not in ROLES:
            raise ValueError('unexpected event or role')
        for name in ('source_id', 'speaker', 'text'):
            _text(getattr(event, name), name)
        if not isinstance(event.subject, str) or not isinstance(event.topic, str):
            raise ValueError('subject and topic must be text')
        instant = _timestamp(event.recorded_at)
        source_clock = (datetime.fromisoformat(event.recorded_at) if isinstance(event.recorded_at, str)
                        else event.recorded_at)
        reported_on = _day(event.reported_on) if event.reported_on is not None else source_clock.date().isoformat()
        event = replace(event, recorded_at=instant, reported_on=reported_on, event_on=_day(event.event_on))
        validated = []
        for claim in claims:
            if event.role != 'user' or not isinstance(claim, Claim) or claim.kind not in KINDS:
                raise ValueError('expected a user-authored supported claim')
            for name in ('key', 'value', 'quote'):
                _text(getattr(claim, name), name)
            if claim.quote not in event.text:
                raise ValueError('claim quote missing from source')
            if claim.kind == 'boundary' and claim.value not in ('allow', 'deny'):
                raise ValueError('unexpected boundary value')
            if claim.kind in {'boundary','appointment','cancel'} and len(_label(claim.key)) > MAX_CONTACT_TOPIC:
                raise ValueError('contact topic too long')
            if (claim.due_at is not None) != (claim.kind == 'appointment'):
                raise ValueError('only appointments require a due time')
            due_at = _timestamp(claim.due_at) if claim.due_at is not None else None
            if due_at is not None and due_at < event.recorded_at:
                raise ValueError('appointment predates its source')
            deliver_at = _timestamp(claim.deliver_at) if claim.deliver_at is not None else due_at
            if deliver_at is not None and (due_at is None or deliver_at < due_at):
                raise ValueError('delivery eligibility cannot precede the requested appointment')
            validated.append(replace(claim, due_at=due_at, deliver_at=deliver_at))
        validated.sort(key=lambda c: (c.kind, c.key))
        if len({(c.kind, c.key) for c in validated}) != len(validated):
            raise ValueError('duplicate claim within source')
        claims_packet = [asdict(c) for c in validated]
        for packet in claims_packet:
            if packet['deliver_at'] == packet['due_at']:
                del packet['deliver_at']  # Preserve idempotency for pre-deferral receipts.
        if clarification_of is not None:
            if not isinstance(clarification_of, (list,tuple)) or len(clarification_of) != 2:
                raise ValueError('expected the user and assistant IDs of the clarified exchange')
            anchor_id, prompt_id = (_text(item, 'clarification source') for item in clarification_of)
            if event.role != 'user' or anchor_id == event.source_id:
                raise ValueError('a clarification must refer to another user turn')
        if clarifying_prompt_id is not None:
            _text(clarifying_prompt_id, 'clarifying prompt source')
            if event.role != 'user':
                raise ValueError('a clarifying exchange must start with a user turn')
        plain_signature = _digest(asdict(event), claims_packet)
        signature = (_digest(plain_signature, clarification_of, clarifying_prompt_id)
                     if clarification_of or clarifying_prompt_id else plain_signature)
        with self._db:
            self._db.execute('BEGIN IMMEDIATE')
            if self._db.execute('SELECT 1 FROM dialog_erased_source WHERE scope=? AND identifier_hash=?',
                                (self.scope, _digest(event.source_id))).fetchone():
                return False
            prior = self._db.execute('SELECT signature,reported_on FROM dialog_event WHERE scope=? AND source_id=?',
                                     (self.scope, event.source_id)).fetchone()
            if prior:
                if prior['reported_on'] is None and clarification_of is None:
                    legacy_event = asdict(event)
                    del legacy_event['reported_on']
                    if prior['signature'] == _digest(legacy_event, claims_packet):
                        self._db.execute('UPDATE dialog_event SET reported_on=?,signature=? WHERE scope=? AND source_id=?',
                                         (reported_on, signature, self.scope, event.source_id))
                        return False
                if prior[0] != signature:
                    if prior[0] == plain_signature and clarification_of is None:
                        # A v4 delivery may already have written this event before a crash.
                        # Keep the original receipt, without inventing a historical prompt.
                        return False
                    raise ValueError('source ID reused with different content or claims')
                return False
            seq = self._db.execute('INSERT INTO dialog_event(scope,source_id,role,speaker,recorded_at,text,'
                'event_on,subject,topic,reported_on,signature) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                (self.scope,event.source_id,event.role,event.speaker,event.recorded_at,event.text,
                 event.event_on,event.subject,event.topic,event.reported_on,signature)).lastrowid
            # Preserve the original signed input on replay. Only grounded owner
            # claims materialize, while the full human utterance stays available.
            validated = [c for c in validated if c.kind != 'preference' or not c.key.startswith('interest:')
                         or supports_self_interest(event.text,c.value)]
            self._db.executemany('INSERT INTO dialog_claim(event_seq,kind,key,value,quote,due_at,deliver_at) VALUES(?,?,?,?,?,?,?)',
                                 [(seq, c.kind, c.key, c.value, c.quote, c.due_at, c.deliver_at) for c in validated])
            # A derived withdrawal is scoped, state-dependent output. The delivery
            # signature remains bound to the original input, including on old retries.
            denied = (bind_interest_denials and event.role == 'user'
                      and self._bind_interest_denials(seq, event.text))
            if clarification_of is not None and not validated and not denied:
                # The previous delivery may have been erased or have no original human text.
                # An absent or differently scoped source can never become an inferred parent.
                self._db.execute(
                    """INSERT INTO dialog_clarification(reply_seq,anchor_seq)
                       SELECT ?,e.seq FROM dialog_event e JOIN dialog_clarifying_prompt p ON p.anchor_seq=e.seq
                       WHERE e.scope=? AND e.source_id=? AND e.speaker=? AND e.role='user'
                         AND p.prompt_id=? AND e.reported_on=? AND e.recorded_at<=?
                         AND NOT EXISTS (SELECT 1 FROM dialog_claim c WHERE c.event_seq=e.seq)""",
                    (seq,self.scope,anchor_id,event.speaker,prompt_id,reported_on,instant))
            if clarifying_prompt_id is not None and not validated and not denied:
                self._db.execute("INSERT INTO dialog_clarifying_prompt VALUES(?,?)", (seq,clarifying_prompt_id))
        return True

    def clarifications(self, source_ids):
        """Return original human continuations only for the requested, still-present anchors."""
        ids = tuple(dict.fromkeys(source_ids))
        if not ids:
            return []
        sql = """SELECT p.source_id AS anchor_source_id, r.source_id, r.text, r.speaker, r.recorded_at
                 FROM dialog_event p JOIN dialog_clarification c ON c.anchor_seq=p.seq
                 JOIN dialog_event r ON r.seq=c.reply_seq WHERE p.scope=? AND r.scope=?
                 AND p.source_id IN (""" + ','.join('?' for _ in ids) + ') ORDER BY r.recorded_at DESC,r.seq DESC'
        return [dict(row) for row in self._db.execute(sql, (self.scope,self.scope,*ids))]

    def source_was_forgotten(self, source_id: str) -> bool:
        return self._db.execute("SELECT 1 FROM dialog_erased_source WHERE scope=? AND identifier_hash=?",
                                (self.scope, _digest(source_id))).fetchone() is not None

    def has_withdrawn_sources(self) -> bool:
        return self._db.execute("SELECT 1 FROM dialog_erased_source WHERE scope=? LIMIT 1",
                                (self.scope,)).fetchone() is not None

    def source_text(self, source_id: str, speaker: str) -> str | None:
        row = self._db.execute(
            "SELECT text FROM dialog_event WHERE scope=? AND source_id=? AND speaker=? AND role='user'",
            (self.scope, source_id, speaker),
        ).fetchone()
        return row[0] if row else None

    def events(self) -> list[Event]:
        rows = self._db.execute('SELECT source_id,role,speaker,recorded_at,text,event_on,subject,topic,reported_on '
                                'FROM dialog_event WHERE scope=? ORDER BY recorded_at,seq', (self.scope,))
        return [Event(**dict(row)) for row in rows]

    def recall_times(self, source_ids):
        ids = sorted(set(source_ids))
        if not ids:
            return {}
        sql = ("SELECT e.source_id,a.last_recalled_at FROM dialog_event e "
               "JOIN dialog_recall_access a ON a.event_seq=e.seq WHERE e.scope=? AND e.source_id IN ("
               + ",".join("?" for _ in ids) + ")")
        return dict(self._db.execute(sql, [self.scope, *ids]))

    def flush_recall_times(self, times):
        """Merge access instants only for still-existing events; erasure wins."""
        with self._db:
            self._db.executemany(
                "INSERT INTO dialog_recall_access(event_seq,last_recalled_at) "
                "SELECT seq,? FROM dialog_event WHERE scope=? AND source_id=? "
                "ON CONFLICT(event_seq) DO UPDATE SET last_recalled_at="
                "max(last_recalled_at,excluded.last_recalled_at)",
                [(_timestamp(when), self.scope, source) for source, when in times.items()],
            )

    def history(self, kind, key, as_of=None) -> list[dict]:
        return self._claim_rows(kind, key, as_of)

    def claims_for_sources(self, source_ids, kind=None):
        ids = sorted(set(source_ids))
        if kind is not None and kind not in KINDS:
            raise ValueError('unknown claim kind')
        if not ids:
            return []
        sql = f'SELECT {_CLAIM_COLUMNS} FROM dialog_claim c JOIN dialog_event e ON c.event_seq=e.seq '
        sql += 'WHERE e.scope=? AND e.source_id IN (' + ','.join('?' for _ in ids) + ')'
        params = [self.scope, *ids]
        if kind is not None:
            sql += ' AND c.kind=?'
            params.append(kind)
        return [_claim_record(row) for row in self._db.execute(sql+_SUPPORTED+' ORDER BY e.recorded_at,e.seq,c.kind,c.key', params)]

    def _claim_rows(self, kind, key, as_of, *, latest_only=False):
        if kind not in KINDS:
            raise ValueError('unknown claim kind')
        sql = f'SELECT {_CLAIM_COLUMNS} FROM dialog_event e JOIN dialog_claim c ON c.event_seq=e.seq '
        sql += 'WHERE e.scope=? AND c.kind=? AND c.key=?' + _SUPPORTED
        params = [self.scope, kind, key]
        if as_of is not None:
            sql += ' AND e.recorded_at<=?'
            params.append(_timestamp(as_of))
        sql += (' ORDER BY e.recorded_at DESC,e.seq DESC LIMIT 1' if latest_only
                else ' ORDER BY e.recorded_at,e.seq')
        rows = [_claim_record(row) for row in self._db.execute(sql, params)]
        for row in rows:
            for field in ('consumed_at', 'retired_at'):
                if as_of is not None and row[field] and row[field] > params[-1]:
                    row[field] = None
        return rows

    def _last_erased(self, kind, key, as_of):
        sql = 'SELECT recorded_at,seq FROM dialog_erased_revision WHERE scope=? AND series_hash=?'
        params = [self.scope, _digest(kind, key)]
        if as_of is not None:
            sql += ' AND recorded_at<=?'
            params.append(_timestamp(as_of))
        row = self._db.execute(sql + ' ORDER BY recorded_at DESC,seq DESC LIMIT 1', params).fetchone()
        return tuple(row) if row else ('', 0)

    @staticmethod
    def _order(row):
        return row['recorded_at'], row['seq']

    @_snapshot
    def current(self, kind, key, as_of=None):
        """Return the effective revision; a hypothesis never becomes an explicit preference."""
        if as_of is None and kind == 'appointment':
            as_of = datetime.now(timezone.utc)
        rows = self._claim_rows(kind, key, as_of, latest_only=kind != 'hypothesis')
        if not rows:
            return None
        row = rows[-1]
        if kind != 'hypothesis' and self._order(row) <= self._last_erased(kind, key, as_of):
            return None
        if kind == 'appointment' and not self._pending(row, as_of):
            return None
        if kind == 'preference':
            interest = key.startswith('interest:')
            if interest and self._interest_barrier(row['speaker'],row['value'],as_of) >= self._order(row):
                return None
            if interest and self._denied_since(row['speaker'],row['value'],self._order(row),as_of):
                return None
            revisions = self.history('retract', key, as_of)
            if any(self._order(r) >= self._order(row) and r['value'] == row['value']
                   and (not interest or row['speaker']==r['speaker']) for r in revisions):
                return None
            erased = self._last_erased('withdraw_value', _digest(key, row['value']), as_of)
            if erased >= self._order(row):
                return None
        if kind == 'hypothesis':
            # Distinct sources with identical quoted evidence are conservatively one observation.
            support = {}
            for item in rows:
                if item['value'] == row['value']:
                    support.setdefault(' '.join(item['quote'].casefold().split()), item['source_id'])
            row.update(support_ids=list(support.values()), support_count=len(support))
        return row

    @_snapshot
    def current_claims(self, kind, as_of=None, *, source_ids=None, include_keys=()):
        """Effective claims. A source filter limits lookup to keys present in retrieved events.

        Supersession is still checked across the entire authorized scope, so filtering by
        a hit for an old revision never restores that obsolete preference.
        """
        if kind not in KINDS:
            raise ValueError('unknown claim kind')
        sql = ('SELECT DISTINCT c.key FROM dialog_claim c JOIN dialog_event e ON c.event_seq=e.seq '
               'WHERE e.scope=? AND c.kind=?')
        params = [self.scope, kind]
        keys = set(include_keys)
        if source_ids is not None:
            ids = sorted(set(source_ids))
            if ids:
                sql += ' AND e.source_id IN (' + ','.join('?' for _ in ids) + ')'
                params.extend(ids)
        if source_ids is None or ids:
            keys.update(k for k, in self._db.execute(sql, params))
        return [row for key in sorted(keys) if (row := self.current(kind, key, as_of)) is not None]

    @_snapshot
    def allows(self, topic, as_of=None, *, default=False):
        """Named grants apply to exact topics; overlapping withdrawals take precedence."""
        target = _label(_text(topic, 'topic'))
        if len(target) > MAX_CONTACT_TOPIC:
            return False
        latest = {}
        for rule in sorted(self.current_claims('boundary', as_of), key=self._order):
            latest[_label(rule['key'])] = rule
        veto = self._erased_overlap('boundary', target, as_of, include_global=False)
        exact_grant = ('', 0)
        global_rule = latest.get('*')
        global_erased = self._last_erased('boundary', '*', as_of)
        if global_erased[0] and (not global_rule or global_erased > self._order(global_rule)):
            veto = max(veto, global_erased)
        for label, row in latest.items():
            if row['value']=='deny' and _overlaps(label, target):
                veto = max(veto, self._order(row))
            elif row['value']=='allow' and label == target:
                exact_grant = self._order(row)
        if veto[0]:
            return exact_grant >= veto
        return bool(exact_grant[0] or (global_rule and global_rule['value']=='allow') or default)

    def _erased_overlap(self, family, target, as_of, *, include_global=True):
        # Erasing a withdrawal cannot turn an older approval into fresh consent.
        # Markers retain only scoped digests; no erased topic or message text is stored.
        if not self._db.execute('SELECT 1 FROM dialog_erased_revision WHERE scope=? LIMIT 1',
                                (self.scope,)).fetchone():
            return ('', 0)
        fragments = _fragments(target)
        if include_global:
            fragments.add('*')
        ids = [_digest(family+':whole', label) for label in fragments]
        ids.append(_digest(family+':contains', target))
        latest = ('', 0)
        for pos in range(0, len(ids), 800):
            group = ids[pos:pos+800]
            sql = ('SELECT recorded_at,seq FROM dialog_erased_revision WHERE scope=? AND series_hash IN ('+
                   ','.join('?' for _ in group)+')')
            params = [self.scope, *group]
            if as_of is not None:
                sql += ' AND recorded_at<=?'
                params.append(_timestamp(as_of))
            row = self._db.execute(sql+' ORDER BY recorded_at DESC,seq DESC LIMIT 1',params).fetchone()
            if row:
                latest = max(latest, tuple(row))
        return latest

    def _pending(self, row, as_of):
        if row['consumed_at'] or row['retired_at'] or _timestamp(as_of) > row['expires_at']:
            return False
        placed = self._order(row)
        label = _label(row['key'])
        if self._erased_overlap('revoke', label, as_of) >= placed:
            return False
        sql = ("SELECT c.key FROM dialog_event e JOIN dialog_claim c ON c.event_seq=e.seq WHERE e.scope=? "
               "AND (e.recorded_at,e.seq)>=(?,?) AND (c.kind='cancel' OR (c.kind='boundary' AND c.value='deny'))")
        params = [self.scope,*placed]
        if as_of is not None:
            sql += ' AND e.recorded_at<=?'
            params.append(_timestamp(as_of))
        for (key,) in self._db.execute(sql, params):
            if _overlaps(_label(key), label):
                return False
        return True

    def due(self, now) -> list[dict]:
        cutoff = _timestamp(now)
        due = [row for row in self.current_claims('appointment', cutoff) if row['deliver_at'] <= cutoff]
        return sorted(due, key=lambda row: (row['deliver_at'], row['seq']))

    def consume(self, source_id, key, now) -> bool:
        """Claim the authorized due appointment once, including across concurrent processes."""
        cutoff = _timestamp(now)
        with self._db:
            self._db.execute('BEGIN IMMEDIATE')
            row = self.current('appointment', key, cutoff)
            if not row or row['source_id'] != source_id or row['deliver_at'] > cutoff:
                return False
            changed = self._db.execute('UPDATE dialog_claim SET consumed_at=? WHERE event_seq=? '
                'AND kind=? AND key=? AND consumed_at IS NULL', (cutoff, row['seq'], 'appointment', key))
            return bool(changed.rowcount)

    def retire_appointment(self, source_id, key, now) -> bool:
        """Cancel a still-current appointment by its source, before or after its due time."""
        cutoff = _timestamp(now)
        with self._db:
            self._db.execute('BEGIN IMMEDIATE')
            row = self.current('appointment', key, cutoff)
            if not row or row['source_id'] != source_id:
                return False
            changed = self._db.execute("UPDATE dialog_claim SET retired_at=? WHERE event_seq=? AND kind='appointment' "
                "AND key=? AND consumed_at IS NULL AND retired_at IS NULL", (cutoff,row['seq'],key))
            return bool(changed.rowcount)

    def _bind_interest_denials(self, seq, text):
        from .dialog_interests import denial_values
        values = denial_values(text)
        self._db.executemany("INSERT OR IGNORE INTO dialog_claim(event_seq,kind,key,value,quote) VALUES(?,'retract',?,?,?)",
                             [(seq,'interest:'+value,value,text) for value in values])
        return bool(values)

    @contextmanager
    def method_reports(self, speaker, as_of):
        """Unpromoted, verbatim method statements in the requested actor's current scope."""
        from .dialog_methods import current_methods
        bound = _timestamp(as_of)
        markers = {}
        def erased_order(key):
            if key not in markers:
                markers[key] = self._last_erased('method', _digest(speaker,*key), bound)
            return markers[key]

        with self.read_snapshot():
            rows = self._db.execute(
                "SELECT seq,source_id,recorded_at,speaker,text FROM dialog_event "
                "WHERE scope=? AND speaker=? AND role='user' AND recorded_at<=? ORDER BY recorded_at DESC,seq DESC",
                (self.scope, _text(speaker, 'speaker'), bound))
            try:
                yield current_methods(rows, erased_order)
            finally:
                rows.close()

    def _interest_barrier(self, speaker, value, as_of):
        from .dialog_interests import interest_label
        return self._last_erased('owner_interest', _digest(speaker,interest_label(value)), as_of)

    def _denied_since(self, speaker, value, placed, as_of):
        from .dialog_interests import denial_values, interest_label
        # Old receipts could keep a withdrawal in prose. Index them once per
        # read transaction, including two independent withdrawals on one turn.
        cache = self._read_cache if self._read_cache is not None else {}
        if 'denials' not in cache:
            index = {}
            originals = self._db.execute("SELECT speaker,text,recorded_at,seq FROM dialog_event WHERE scope=? "
                                         "AND role='user' ORDER BY recorded_at,seq", (self.scope,))
            for who, text, at, seq in originals:
                for label in denial_values(text):
                    index.setdefault((who,label), []).append((at,seq))
            cache['denials'] = index
        dates = cache['denials'].get((speaker,interest_label(value)), ())
        next_index = bisect_right(dates, placed)
        return next_index < len(dates) and (as_of is None or dates[next_index][0] <= _timestamp(as_of))

    @_snapshot
    def habitual_source_current(self, source_id, value, as_of):
        """Apply the native revision and erasure ledger to an original-only habitual report."""
        key = 'interest:'+value
        source = self._db.execute("SELECT seq,speaker,recorded_at FROM dialog_event WHERE scope=? AND source_id=? "
                                  "AND role='user' AND recorded_at<=?", (self.scope,source_id,_timestamp(as_of))).fetchone()
        if not source:
            return False
        placed = self._order(source)
        erased = max(self._interest_barrier(source['speaker'],value,as_of), self._last_erased('preference',key,as_of),
                     self._last_erased('withdraw_value',_digest(key,value),as_of))
        return placed > erased and not any(self._order(r) >= placed and r['speaker']==source['speaker'] and r['value']==value
                                           for r in self.history('retract',key,as_of))

    def _forget(self, row):
        from .dialog_interests import denial_values, habitual_values, interest_label
        from .dialog_methods import method_markers
        from .implicit_preference import implicit_assertions
        seq, source_id, recorded_at = row
        source = self._db.execute("SELECT role,speaker,text FROM dialog_event WHERE seq=? AND scope=?",
                                  (seq,self.scope)).fetchone()
        values = set()
        if source['role'] == 'user':
            # Late or pre-upgrade deliveries can lack a typed claim. Keep only
            # an actor-bound digest, even when the older positive has not arrived.
            values.update(denial_values(source['text']))
            values.update(habitual_values(source['text']))
            method_keys = {key for item in implicit_assertions(source['text']) for key in method_markers(item)}
            self._db.executemany('INSERT OR IGNORE INTO dialog_erased_revision VALUES(?,?,?,?)',
                                 [(self.scope,_digest('method',_digest(source['speaker'],*key)),recorded_at,seq)
                                  for key in method_keys])
        for kind, key, value in self._db.execute('SELECT kind,key,value FROM dialog_claim WHERE event_seq=?', (seq,)):
            if key.startswith('interest:') and kind in {'preference','retract'}:
                if kind == 'retract' or supports_self_interest(source['text'],value):
                    values.add(interest_label(value))
                continue
            series = [kind] if kind != 'hypothesis' else []
            if kind == 'cancel' or (kind == 'boundary' and value == 'deny'):
                series.append('revoke')
            if kind == 'retract':
                self._db.execute('INSERT OR IGNORE INTO dialog_erased_revision VALUES(?,?,?,?)',
                    (self.scope, _digest('withdraw_value', _digest(key, value)), recorded_at, seq))
            for family in series:
                self._db.execute('INSERT OR IGNORE INTO dialog_erased_revision VALUES(?,?,?,?)',
                                 (self.scope, _digest(family, key), recorded_at, seq))
                if family in {'revoke','boundary'}:
                    label = _label(key)
                    marks = {_digest(family+':whole', label)}
                    marks.update(_digest(family+':contains', fragment) for fragment in _fragments(label))
                    self._db.executemany('INSERT OR IGNORE INTO dialog_erased_revision VALUES(?,?,?,?)',
                                         ((self.scope,marker,recorded_at,seq) for marker in marks))
        self._db.executemany('INSERT OR IGNORE INTO dialog_erased_revision VALUES(?,?,?,?)',
                             [(self.scope,_digest('owner_interest',_digest(source['speaker'],v)),recorded_at,seq)
                              for v in values])
        self._db.execute('INSERT OR IGNORE INTO dialog_erased_source VALUES(?,?)', (self.scope, _digest(source_id)))
        self._db.execute('DELETE FROM dialog_event WHERE scope=? AND seq=?', (self.scope, seq))

    def forget_source(self, source_id) -> bool:
        _text(source_id, 'source_id')
        with self._db:
            self._db.execute('BEGIN IMMEDIATE')
            row = self._db.execute('SELECT seq,source_id,recorded_at FROM dialog_event WHERE scope=? AND source_id=?',
                                   (self.scope, source_id)).fetchone()
            if row is None:
                self._db.execute('INSERT OR IGNORE INTO dialog_erased_source VALUES(?,?)',
                                 (self.scope, _digest(source_id)))
                return False
            self._forget(row)
            return True

    def forget_subject(self, subject) -> int:
        """Erase events matching an exact speaker, subject, topic or curated claim subject."""
        _text(subject, 'subject')
        with self._db:
            self._db.execute('BEGIN IMMEDIATE')
            rows = self._db.execute('SELECT seq,source_id,recorded_at FROM dialog_event e WHERE scope=? '
                'AND (speaker=? OR subject=? OR topic=? OR EXISTS(SELECT 1 FROM dialog_claim c '
                'WHERE e.seq=c.event_seq AND (c.key IN (?,?) OR '
                '(c.kind IN (\'preference\',\'hypothesis\',\'retract\') AND c.value=?))))',
                (self.scope, subject, subject, subject, subject, 'interest:'+subject, subject)).fetchall()
            for row in rows:
                self._forget(row)
            return len(rows)
