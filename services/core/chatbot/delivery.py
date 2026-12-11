from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time
from uuid import UUID, uuid4

from services.core.chatbot.event_dedup import EventClaim
from packages.protocol.contracts.identity import PlatformIdentity


from packages.protocol.contracts.delivery import exchange_turn_id


class DeliveryLedger:
    """Single-runtime outbox. Transport acknowledgement is not recipient delivery."""

    def __init__(self, path: str | Path):
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._owner = os.open(str(self.path) + '.lock', os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(self._owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
            os.fchmod(fd, 0o600)
            os.close(fd)
            directory_fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
            self.db = sqlite3.connect(self.path, isolation_level=None)
            self.db.row_factory = sqlite3.Row
            self.db.execute('PRAGMA synchronous=FULL')
            self.db.executescript('''
                CREATE TABLE IF NOT EXISTS delivery (
                    id TEXT PRIMARY KEY,
                    state TEXT NOT NULL CHECK(state IN
                        ('prepared','sending','delivered','committed','delivery_uncertain')),
                    payload TEXT NOT NULL,
                    updated REAL NOT NULL,
                    answer_status TEXT
                );
                CREATE TABLE IF NOT EXISTS mind_handoff (
                    delivery_id TEXT PRIMARY KEY REFERENCES delivery(id),
                    mode TEXT NOT NULL CHECK(mode IN ('active', 'shadow'))
                );
                CREATE TABLE IF NOT EXISTS delivery_event (
                    platform TEXT NOT NULL, scope TEXT NOT NULL, event TEXT NOT NULL,
                    delivery_id TEXT NOT NULL REFERENCES delivery(id),
                    PRIMARY KEY(platform, scope, event)
                );
            ''')
            self.db.execute('PRAGMA foreign_keys=ON')
            columns = {row["name"] for row in self.db.execute("PRAGMA table_info(delivery)")}
            if "answer_status" not in columns:
                self.db.execute("ALTER TABLE delivery ADD COLUMN answer_status TEXT")
            if "context_scope" not in columns:
                self.db.execute("ALTER TABLE delivery ADD COLUMN context_scope TEXT")
            if "context_ack_at" not in columns:
                self.db.execute("ALTER TABLE delivery ADD COLUMN context_ack_at REAL")
            self.db.execute("""UPDATE delivery SET state='delivery_uncertain',
                answer_status=CASE WHEN answer_status='pending' THEN 'skipped_delivery_uncertain'
                                   ELSE answer_status END WHERE state='sending'""")
        except BaseException:
            if hasattr(self, "db"):
                self.db.close()
            os.close(self._owner)
            raise

    def close(self) -> None:
        self.db.close()
        os.close(self._owner)

    def find(self, claims: Sequence[EventClaim]) -> sqlite3.Row | None:
        ids = set()
        for claim in claims:
            row = self.db.execute(
                'SELECT delivery_id FROM delivery_event WHERE platform=? AND scope=? AND event=?',
                (claim.platform, claim.account_scope, claim.event_id),
            ).fetchone()
            if row:
                ids.add(row[0])
        if len(ids) > 1:
            raise ValueError('events belong to different persisted deliveries')
        if not ids:
            return None
        row = self.get(ids.pop())
        # Never absorb a new event into an already prepared reply.
        count = sum(self.db.execute(
            'SELECT 1 FROM delivery_event WHERE platform=? AND scope=? AND event=?',
            (c.platform, c.account_scope, c.event_id),
        ).fetchone() is not None for c in claims)
        if count != len(claims):
            raise ValueError('new events must not be batched with a persisted delivery')
        return row

    def get(self, delivery_id: str) -> sqlite3.Row:
        row = self.db.execute('SELECT * FROM delivery WHERE id=?', (delivery_id,)).fetchone()
        if row is None:
            raise KeyError(delivery_id)
        return row

    def prepare(self, payload: dict, claims: Sequence[EventClaim], *, delivery_id: str | None = None,
                pending_answer: bool = False) -> sqlite3.Row:
        delivery_id = uuid4().hex if delivery_id is None else UUID(delivery_id).hex
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        self.db.execute('BEGIN IMMEDIATE')
        try:
            self.db.execute("INSERT INTO delivery(id,state,payload,updated,answer_status) VALUES (?,?,?,?,?)",
                            (delivery_id, "prepared", encoded, time.time(), "pending" if pending_answer else None))
            for c in claims:
                self.db.execute('INSERT INTO delivery_event VALUES (?, ?, ?, ?)',
                                (c.platform, c.account_scope, c.event_id, delivery_id))
            self.db.execute('COMMIT')
        except BaseException:
            self.db.execute('ROLLBACK')
            raise
        return self.get(delivery_id)

    def transition(self, delivery_id: str, old: str, new: str, *, context_scope: str | None = None) -> None:
        allowed = {('prepared', 'sending'), ('sending', 'delivered'),
                   ('sending', 'delivery_uncertain'), ('delivered', 'committed')}
        if (old, new) not in allowed:
            raise ValueError('invalid delivery transition')
        if context_scope is not None and (old, new) != ("sending", "delivered"):
            raise ValueError("working context requires a confirmed send")
        now = time.time()
        cursor = self.db.execute(
            """UPDATE delivery SET state=?, updated=?,
               context_scope=COALESCE(?, context_scope),
               context_ack_at=CASE WHEN ? IS NOT NULL THEN ? ELSE context_ack_at END,
               answer_status=CASE
               WHEN ?='delivery_uncertain' AND answer_status='pending' THEN 'skipped_delivery_uncertain'
               ELSE answer_status END WHERE id=? AND state=?""",
            (new, now, context_scope, context_scope, now, new, delivery_id, old),
        )
        if cursor.rowcount != 1:
            raise RuntimeError('delivery state changed')

    def commit_with_handoff(self, delivery_id: str, mode: str | None) -> None:
        """Commit the exchange and durable local handoff together; a retry never sends it again."""
        if mode is None:
            self.transition(delivery_id, "delivered", "committed")
            return
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.transition(delivery_id, "delivered", "committed")
            self.db.execute("INSERT INTO mind_handoff VALUES (?,?)", (delivery_id, mode))
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    @staticmethod
    def needs_character_recovery(path: Path, mode: str) -> bool:
        """Probe without creating or migrating the desktop's ledger or initializing its models."""
        if not path.is_file():
            return False
        from contextlib import closing

        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            tables = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('delivery','mind_handoff')")}
            if "mind_handoff" in tables and db.execute(
                "SELECT 1 FROM mind_handoff WHERE mode=? LIMIT 1", (mode,)
            ).fetchone():
                return True
            if "delivery" in tables:
                return db.execute("SELECT 1 FROM delivery WHERE state='delivered' LIMIT 1").fetchone() is not None
        return False

    def pending_mind(self, mode: str):
        return self.db.execute(
            """SELECT d.id,d.payload FROM mind_handoff h JOIN delivery d ON h.delivery_id=d.id
               WHERE h.mode=? AND d.state='committed' ORDER BY d.updated,d.id""", (mode,),
        ).fetchall()

    def finish_handoff(self, delivery_id: str) -> None:
        self.db.execute("DELETE FROM mind_handoff WHERE delivery_id=?", (delivery_id,))

    def replace_prepared_payload(self, delivery_id: str, payload: dict) -> None:
        """Preserve event claims when an unsent reply must become a local notice."""
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        cursor = self.db.execute(
            """UPDATE delivery SET payload=?, updated=?, answer_status=CASE WHEN answer_status='pending'
               THEN 'skipped_replaced' ELSE answer_status END WHERE id=? AND state='prepared'""",
            (encoded, time.time(), delivery_id),
        )
        if cursor.rowcount != 1:
            raise RuntimeError('delivery state changed')

    def finish_answer(self, delivery_id: str, status: str) -> None:
        """Only a confirmed delivery can complete or skip an authorized answer receipt."""
        if status not in {"recorded", "recorded_background_deferred", "skipped_no_live_receipt",
                          "skipped_authorization"}:
            raise ValueError("invalid graph answer disposition")
        cursor = self.db.execute(
            "UPDATE delivery SET answer_status=? WHERE id=? AND state='delivered' AND answer_status='pending'",
            (status, delivery_id),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("answer receipt already changed")

    def pending_commits(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM delivery WHERE state='delivered' ORDER BY updated, id").fetchall()

    def recent_context_recovery(self, max_messages: int):
        # Only deliveries marked at actual acknowledgement by the new runtime.
        # Do not bulk import legacy committed conversations.
        return self.db.execute("""SELECT * FROM (
            SELECT *, row_number() OVER (
                PARTITION BY context_scope ORDER BY context_ack_at DESC, id DESC
            ) AS context_rank FROM delivery
            WHERE context_scope IS NOT NULL AND context_ack_at IS NOT NULL
              AND state IN ('delivered','committed')
        ) WHERE context_rank <= ? ORDER BY context_ack_at, id""",
            (max(1, max_messages // 2),)).fetchall()

    @staticmethod
    def payload(identity, conversation_key: str | None, user_text: str,
                reply_text: str, *, commit: bool) -> dict:
        return {'version': 2, 'identity': asdict(identity),
                'conversation_key': conversation_key or identity.key,
                'user_text': user_text, 'reply_text': reply_text, 'commit': commit}


def write_exchange(root: Path, delivery_id: str, payload: dict) -> None:
    """Idempotent journal projection, independent of non-idempotent pending.txt appends."""
    identity = PlatformIdentity(**payload['identity'])
    directory = root / identity.platform / identity.storage_key
    directory.mkdir(parents=True, exist_ok=True)
    identity.write_metadata(directory)
    target = directory / f'delivery-{delivery_id}.ready.txt'
    records = []
    for role, content in [('user', payload['user_text']), ('assistant', payload['reply_text'])]:
        evidence = {'origin': 'source' if role == 'user' else 'system',
                    'status': 'unknown' if role == 'user' else 'mixed',
                    'generation': 0 if role == 'user' else 1}
        record = dict(payload['identity'], exchange=1, delivery_id=delivery_id,
                      role=role, content=content)
        records.append('[[memory ' + json.dumps(evidence, ensure_ascii=False) + ']]\n'
                       + 'conversation_record: ' + json.dumps(record, ensure_ascii=False, sort_keys=True) + '\n\n')
    content = ''.join(records).encode('utf-8')
    if target.exists():
        if hashlib.sha256(target.read_bytes()).digest() != hashlib.sha256(content).digest():
            raise ValueError('delivery journal content mismatch')
        return
    temporary = target.with_suffix('.tmp')
    fd = os.open(temporary, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, target)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
