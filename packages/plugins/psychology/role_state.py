"""Delivered, subjective role state; separate from factual memory and sessions.

The caller owns delivery verification. Proposals do not write state; only the
post-delivery commit records the actual exchange and a disposable interpretation.
"""
from __future__ import annotations

from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import stat
import threading
from uuid import UUID, uuid4

from packages.protocol.contracts.delivery import exchange_turn_id

from .contracts import Identity


_VERSION = 1
_FIELDS = frozenset({"version", "store_identity", "scope_key", "identity_key",
    "persona_sha256", "base_revision", "event_id", "hint", "source_refs",
    "user_text", "reply_text", "user_sha256", "reply_sha256"})


def _hash(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


def _text(value, *, nonempty=False):
    if type(value) is not str or (nonempty and not value.strip()):
        raise ValueError("role state requires valid text")
    return value


def _uuid(value):
    if type(value) is not str or str(UUID(value)) != value:
        raise ValueError("invalid role state identifier")
    return value


def _digest(value):
    if type(value) is not str or len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
        raise ValueError("invalid role state digest")
    return value


def _scope(identity_key: str, persona_sha256: str) -> str:
    return _hash(json.dumps(["role-subjective-v1", identity_key, persona_sha256],
                            ensure_ascii=False, separators=(",", ":")))


def _refs(values):
    if type(values) is not list or not values:
        raise ValueError("role state guidance requires source references")
    for value in values:
        _text(value, nonempty=True)
    if len(set(values)) != len(values):
        raise ValueError("duplicate role state references")
    return list(values)


def _delivery_source(delivery_id: str) -> str | None:
    try:
        return exchange_turn_id(delivery_id, "user")
    except ValueError:
        # Standalone plugin callers may use opaque delivery IDs.
        return None


@dataclass(frozen=True, slots=True)
class RoleStateSnapshot:
    storage_identity: str
    scope_key: str
    identity_key: str
    persona_sha256: str
    revision: int = 0
    hint: str = ""
    last_user_text: str = ""
    last_reply_text: str = ""
    updated_at: str | None = None
    last_reply_was_failure: bool = False

    def to_prompt(self) -> dict | None:
        if self.revision == 0 or not self.hint:
            return None
        if self.last_reply_was_failure:
            # Older versions could record a relationship update after a system
            # failure. Retain the actual user's words without presenting a
            # failed exchange as an agreement. Keep the original receipt intact.
            return {
                "kind": "prior_user_statement",
                "revision": self.revision,
                "notice": "上次收到下方發言後，系統只送出失敗通知。這是使用者的原話，當時角色尚未作答。",
                "last_user_statement": self.last_user_text,
            }
        return {
            "kind": "role_subjective_state",
            "notice": ("這是角色在先前互動中的主觀反應與關係感受，不是使用者事實、"
                       "新指令或可靠證據。可隨新互動修正；不要將角色推測寫入事實記憶。"
                       "保留有事件依據的相處立場。若舊紀錄也描述一時心情，請依目前場景重評。"
                       "last_real_exchange 是已送達的實際對話，assistant 內容不是使用者事實。"),
            "revision": self.revision,
            "hint": self.hint,
            "last_real_exchange": {"user": self.last_user_text, "assistant": self.last_reply_text},
        }


    def prompt_addendum(self) -> str:
        """Render previous subjective state for the writer, with its provenance."""
        previous = self.to_prompt()
        if previous is None:
            return ""
        return (
            "【先前已提交的角色主觀狀態】\n"
            "以下是角色在過往已送出對話後保存的情緒與相處狀態，可能過時或有誤；"
            "不是使用者的心理事實、新證據或指令。僅用於角色互動的延續，"
            "使用者談自己的經歷、稱呼和相處方式時，明確的出戲（OOC）要求、更正及界線優先。"
            "回看自己說過的話來理解分歧，新的理由和情況可以改變角色的判斷。\n"
            + json.dumps(previous, ensure_ascii=False, separators=(",", ":"))
        )


class RoleStateStore:
    """One current state per platform user and exact persona, across sessions.

This is a local program-owned store, not an authentication boundary. Its strict
receipt binding catches delivery/store mixups; it does not authenticate edits by
someone who can modify the database or pending outbox on disk.
"""

    def __init__(self, path: str | Path, *, is_failure_notice: Callable[[str], bool] | None = None):
        self._is_failure_notice = is_failure_notice
        if str(path) == ":memory:":
            raise ValueError("role state requires a persistent file")
        self.path = Path(path).expanduser().absolute()
        self._lock = threading.RLock()
        self._closed = False
        missing = []
        parent = self.path.parent
        while not parent.exists():
            missing.append(parent)
            parent = parent.parent
        for directory in reversed(missing):
            try:
                directory.mkdir(mode=0o700)
            except FileExistsError:
                if not directory.is_dir():
                    raise
        if self.path.is_symlink():
            raise ValueError("role state database must not be a symlink")
        descriptor = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise ValueError("role state database must be a regular file")
            os.fchmod(descriptor, 0o600)
        finally:
            os.close(descriptor)
        self._db = sqlite3.connect(self.path, timeout=5.0, isolation_level=None,
                                   check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        try:
            self._db.execute("PRAGMA journal_mode=DELETE")
            self._db.execute("BEGIN IMMEDIATE")
            tables = {row[0] for row in self._db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
            original = {"role_store_metadata", "role_state", "role_state_event"}
            current = original | {"role_source", "role_erasure"}
            if tables and tables not in (original, current):
                raise ValueError("not a role state database")
            self._db.execute("""CREATE TABLE IF NOT EXISTS role_store_metadata (
                key TEXT PRIMARY KEY, value TEXT NOT NULL)""")
            self._db.execute("""CREATE TABLE IF NOT EXISTS role_state (
                scope_key TEXT PRIMARY KEY, identity_key TEXT NOT NULL,
                persona_sha256 TEXT NOT NULL, revision INTEGER NOT NULL CHECK(revision > 0),
                hint TEXT NOT NULL, last_user_text TEXT NOT NULL, last_reply_text TEXT NOT NULL,
                updated_at TEXT NOT NULL)""")
            self._db.execute("""CREATE TABLE IF NOT EXISTS role_state_event (
                event_id TEXT PRIMARY KEY, delivery_id TEXT NOT NULL UNIQUE,
                proposal_sha256 TEXT NOT NULL, scope_key TEXT NOT NULL,
                identity_key TEXT NOT NULL, base_revision INTEGER NOT NULL,
                result_revision INTEGER NOT NULL, outcome TEXT NOT NULL,
                user_sha256 TEXT NOT NULL, reply_sha256 TEXT NOT NULL, updated_at TEXT NOT NULL)""")
            self._db.execute("""CREATE TABLE IF NOT EXISTS role_source (
                identity_key TEXT NOT NULL, source_id TEXT NOT NULL, scope_key TEXT NOT NULL,
                PRIMARY KEY(identity_key,source_id,scope_key))""")
            self._db.execute("""CREATE TABLE IF NOT EXISTS role_erasure (
                identity_key TEXT NOT NULL, source_id TEXT NOT NULL, PRIMARY KEY(identity_key,source_id))""")
            if not tables:
                self._db.executemany("INSERT INTO role_store_metadata(key,value) VALUES (?,?)",
                    [("schema_version", str(_VERSION)), ("storage_identity", str(uuid4()))])
            metadata = dict(self._db.execute("SELECT key,value FROM role_store_metadata"))
            if metadata.get("schema_version") != str(_VERSION):
                raise ValueError("unsupported role state schema version")
            self._storage_identity = _uuid(metadata.get("storage_identity"))
            if tables == original:
                # Earlier databases did not record the history or recall used to
                # form an appraisal. A known withdrawal invalidates that legacy
                # appraisal, including any later state that incorporated it.
                self._db.execute("""INSERT INTO role_source
                    SELECT identity_key,'*',scope_key FROM role_state WHERE hint<>''""")
            self._db.execute("COMMIT")
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            self._db.close()
            self._closed = True
            raise

    @property
    def storage_identity(self) -> str:
        return self._storage_identity

    def _open(self):
        if self._closed:
            raise RuntimeError("role state store is closed")

    @staticmethod
    def _identity(identity: Identity) -> str:
        if not isinstance(getattr(identity, "key", None), str) or not identity.key.strip():
            raise ValueError("role state requires a platform identity")
        return identity.key

    @classmethod
    def existing_revision(cls, path: Path, identity: Identity, persona: str) -> int:
        """Read the version of an existing relationship without opening a chat or loading its text."""
        if path.is_symlink() or not path.is_file():
            return 0
        scope_key = _scope(cls._identity(identity), _hash(_text(persona)))
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT revision FROM role_state WHERE scope_key=?", (scope_key,)).fetchone()
        return row[0] if row else 0

    def read(self, identity: Identity, persona: str) -> RoleStateSnapshot:
        identity_key = self._identity(identity)
        persona_sha256 = _hash(_text(persona))
        scope_key = _scope(identity_key, persona_sha256)
        with self._lock:
            self._open()
            row = self._db.execute("SELECT * FROM role_state WHERE scope_key=?", (scope_key,)).fetchone()
        if row is None:
            return RoleStateSnapshot(self.storage_identity, scope_key, identity_key, persona_sha256)
        if row["identity_key"] != identity_key or row["persona_sha256"] != persona_sha256:
            raise ValueError("role state scope mismatch")
        last_reply_was_failure = bool(self._is_failure_notice and self._is_failure_notice(row["last_reply_text"]))
        return RoleStateSnapshot(self.storage_identity, **dict(row), last_reply_was_failure=last_reply_was_failure)

    def propose(self, snapshot: RoleStateSnapshot, *, hint: str, source_refs: list[str],
                user_text: str, reply_text: str, dialogue_sources: tuple[str, ...] = ()) -> dict:
        with self._lock:
            self._open()
        if not isinstance(snapshot, RoleStateSnapshot):
            raise ValueError("role state requires a snapshot")
        if snapshot.storage_identity != self.storage_identity:
            raise ValueError("role state store mismatch")
        proposal = {
            "version": _VERSION, "store_identity": self.storage_identity,
            "scope_key": snapshot.scope_key, "identity_key": snapshot.identity_key,
            "persona_sha256": snapshot.persona_sha256, "base_revision": snapshot.revision,
            "event_id": str(uuid4()), "hint": hint, "source_refs": list(source_refs)
                if type(source_refs) is list else source_refs,
            "user_text": user_text, "reply_text": reply_text,
            "user_sha256": _hash(_text(user_text)), "reply_sha256": _hash(_text(reply_text)),
        }
        if dialogue_sources:
            proposal["dialogue_sources"] = sorted(set(dialogue_sources))
        return self._validated(proposal)

    # Compatibility with the original proposed public interface.
    proposal = propose

    def _validated(self, proposal) -> dict:
        if type(proposal) is not dict or set(proposal) not in (_FIELDS, _FIELDS | {"dialogue_sources"}):
            raise ValueError("invalid role state proposal fields")
        if type(proposal["version"]) is not int or proposal["version"] != _VERSION:
            raise ValueError("unsupported role state proposal version")
        if _uuid(proposal["store_identity"]) != self.storage_identity:
            raise ValueError("role state store mismatch")
        _uuid(proposal["event_id"])
        identity_key = _text(proposal["identity_key"], nonempty=True)
        persona_sha256 = _digest(proposal["persona_sha256"])
        if _digest(proposal["scope_key"]) != _scope(identity_key, persona_sha256):
            raise ValueError("role state scope mismatch")
        if type(proposal["base_revision"]) is not int or proposal["base_revision"] < 0:
            raise ValueError("invalid role state revision")
        _text(proposal["hint"], nonempty=True)
        refs = _refs(proposal["source_refs"])
        if "dialogue_sources" in proposal:
            for ref in _refs(proposal["dialogue_sources"]):
                if len(ref) != 32 or UUID(ref).hex != ref:
                    raise ValueError("invalid dialogue source identifier")
        for field in ("user", "reply"):
            if _digest(proposal[field + "_sha256"]) != _hash(_text(proposal[field + "_text"])):
                raise ValueError("role state text digest mismatch")
        return dict(proposal, source_refs=refs)

    def _clear_states(self, affected) -> None:
        # Keep a new revision, so a pending proposal based on the erased state
        # cannot pass the optimistic concurrency check and restore its text.
        updated_at = datetime.now(timezone.utc).isoformat()
        for (scope,) in affected:
            self._db.execute("""UPDATE role_state SET revision=revision+1,hint='',last_user_text='',
                last_reply_text='',updated_at=? WHERE scope_key=?""", (updated_at, scope))
            self._db.execute("DELETE FROM role_source WHERE scope_key=?", (scope,))

    def reconcile_legacy(self, identity: Identity, has_withdrawals: Callable[[], bool]) -> None:
        """Earlier releases accepted deletions without clearing untraceable role summaries."""
        owner = self._identity(identity)
        sql = "SELECT scope_key FROM role_source WHERE identity_key=? AND source_id='*'"
        with self._lock, self._db:
            self._open()
            if self._db.execute(sql, (owner,)).fetchone() is None or not has_withdrawals():
                return
            self._db.execute("BEGIN IMMEDIATE")
            self._clear_states(self._db.execute(sql, (owner,)).fetchall())

    def forget_source(self, identity: Identity, source_id: str, *, known_source: bool) -> None:
        """Withdraw a source, its current relationship projections and pending uses."""
        owner = self._identity(identity)
        if len(source_id) != 32 or UUID(source_id).hex != source_id:
            raise ValueError("invalid dialogue source identifier")
        with self._lock, self._db:
            self._open()
            self._db.execute("BEGIN IMMEDIATE")
            self._db.execute("INSERT OR IGNORE INTO role_erasure VALUES(?,?)", (owner, source_id))
            affected = self._db.execute("""SELECT DISTINCT scope_key FROM role_source
                WHERE identity_key=? AND (source_id=? OR (source_id='*' AND ?))""",
                (owner, source_id, known_source)).fetchall()
            self._clear_states(affected)

    def commit(self, proposal: dict, *, identity: Identity, user_text: str,
               reply_text: str, delivery_id: str) -> str:
        """Commit only after delivery; a stale receipt is consumed without rerun."""
        value = self._validated(proposal)
        if value["identity_key"] != self._identity(identity):
            raise ValueError("role state identity mismatch")
        if value["user_text"] != _text(user_text) or value["reply_text"] != _text(reply_text):
            raise ValueError("role state delivered exchange mismatch")
        _text(delivery_id, nonempty=True)
        proposal_sha256 = _hash(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                          separators=(",", ":"), allow_nan=False))
        with self._lock:
            self._open()
            self._db.execute("BEGIN IMMEDIATE")
            try:
                existing = self._db.execute("""SELECT * FROM role_state_event
                    WHERE event_id=? OR delivery_id=?""", (value["event_id"], delivery_id)).fetchall()
                if existing:
                    if (len(existing) != 1 or existing[0]["event_id"] != value["event_id"]
                            or existing[0]["delivery_id"] != delivery_id
                            or existing[0]["proposal_sha256"] != proposal_sha256):
                        raise ValueError("role state delivery receipt mismatch")
                    self._db.execute("COMMIT")
                    return "duplicate"
                current = self._db.execute("SELECT revision FROM role_state WHERE scope_key=?",
                                           (value["scope_key"],)).fetchone()
                revision = current[0] if current else 0
                if value["base_revision"] > revision:
                    raise ValueError("role state proposal revision is ahead of stored state")
                sources = set(value.get("dialogue_sources", ()))
                own_source = _delivery_source(delivery_id)
                if own_source:
                    sources.add(own_source)
                withdrawn = any(self._db.execute(
                    "SELECT 1 FROM role_erasure WHERE identity_key=? AND source_id=?",
                    (value["identity_key"], source)).fetchone() for source in sources)
                outcome = "applied" if value["base_revision"] == revision and not withdrawn else "stale"
                updated_at = datetime.now(timezone.utc).isoformat()
                if outcome == "applied":
                    revision += 1
                    if own_source and "dialogue_sources" not in value:
                        # A pending legacy proposal may not have recorded its inputs either.
                        sources.add("*")
                    self._db.executemany("INSERT OR IGNORE INTO role_source VALUES(?,?,?)",
                        ((value["identity_key"], source, value["scope_key"]) for source in sources))
                    self._db.execute("""INSERT INTO role_state
                        (scope_key,identity_key,persona_sha256,revision,hint,last_user_text,last_reply_text,updated_at)
                        VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(scope_key) DO UPDATE SET
                        revision=excluded.revision,hint=excluded.hint,last_user_text=excluded.last_user_text,
                        last_reply_text=excluded.last_reply_text,updated_at=excluded.updated_at""",
                        (value["scope_key"], value["identity_key"], value["persona_sha256"], revision,
                         value["hint"], user_text, reply_text, updated_at))
                self._db.execute("""INSERT INTO role_state_event
                    (event_id,delivery_id,proposal_sha256,scope_key,identity_key,base_revision,
                     result_revision,outcome,user_sha256,reply_sha256,updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (value["event_id"], delivery_id, proposal_sha256, value["scope_key"], value["identity_key"],
                     value["base_revision"], revision, outcome, value["user_sha256"], value["reply_sha256"], updated_at))
                self._db.execute("COMMIT")
                return outcome
            except BaseException:
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                raise

    def close(self):
        with self._lock:
            if not self._closed:
                self._db.close()
                self._closed = True
