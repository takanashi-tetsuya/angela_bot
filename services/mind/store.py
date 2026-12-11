"""Private, owner-scoped journal. Model inference always runs outside its transactions."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import time
from uuid import NAMESPACE_URL, uuid5

from .model import ActionIntent, BoardCard, BoardState, FeaturePreference, MindEvent, MindNote, MindSnapshot, ThoughtDraft
from .relevance import terms


_CARDS = {card.id: card for card in (
    BoardCard(id="moon", label="月", color="#e9c982"),
    BoardCard(id="sea", label="海", color="#557f9c"),
    BoardCard(id="forest", label="森", color="#516e59"),
)}
_SCHEMA = """
CREATE TABLE IF NOT EXISTS mind_state (
 owner TEXT PRIMARY KEY, version INTEGER NOT NULL DEFAULT 0, focus TEXT,
 consumed INTEGER NOT NULL DEFAULT 0, next_wake REAL NOT NULL DEFAULT 0,
 wake_paused INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS events (
 seq INTEGER PRIMARY KEY, owner TEXT NOT NULL, id TEXT NOT NULL UNIQUE,
 producer TEXT NOT NULL, source_id TEXT NOT NULL, kind TEXT NOT NULL,
 at REAL NOT NULL, audience TEXT NOT NULL, text TEXT NOT NULL,
 revoked INTEGER NOT NULL DEFAULT 0, reviewed INTEGER NOT NULL DEFAULT 0, UNIQUE(owner,producer,source_id));
CREATE INDEX IF NOT EXISTS mind_events_order ON events(owner,seq);
CREATE INDEX IF NOT EXISTS mind_events_producer ON events(owner,producer,revoked,seq);
CREATE TABLE IF NOT EXISTS notes (
 seq INTEGER PRIMARY KEY, owner TEXT NOT NULL, id TEXT NOT NULL UNIQUE,
 text TEXT NOT NULL, kind TEXT NOT NULL, activity TEXT, emotion TEXT NOT NULL DEFAULT 'neutral', speak INTEGER NOT NULL DEFAULT 0, utterance TEXT, at REAL NOT NULL,
 revisit_at REAL NOT NULL, audience TEXT NOT NULL, valid INTEGER NOT NULL DEFAULT 1,
 revisited INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS mind_notes_order ON notes(owner,valid,seq);
CREATE INDEX IF NOT EXISTS mind_notes_due ON notes(owner,valid,revisit_at);
CREATE TABLE IF NOT EXISTS feature_preferences (
 note_id TEXT PRIMARY KEY REFERENCES notes(id), capability TEXT NOT NULL, extension TEXT);
CREATE TABLE IF NOT EXISTS note_terms (
 owner TEXT NOT NULL, term TEXT NOT NULL, note_id TEXT NOT NULL REFERENCES notes(id),
 PRIMARY KEY(owner,term,note_id));
CREATE INDEX IF NOT EXISTS mind_erase_terms ON note_terms(note_id);
CREATE TABLE IF NOT EXISTS note_links (
 owner TEXT NOT NULL, note_id TEXT NOT NULL REFERENCES notes(id),
 source TEXT NOT NULL, declared INTEGER NOT NULL, PRIMARY KEY(note_id,source));
CREATE INDEX IF NOT EXISTS mind_source ON note_links(owner,source);
CREATE TABLE IF NOT EXISTS effects (
 id TEXT PRIMARY KEY, owner TEXT NOT NULL, note_id TEXT NOT NULL REFERENCES notes(id),
 capability TEXT NOT NULL, parameters TEXT NOT NULL, status TEXT NOT NULL, receipt TEXT);
CREATE INDEX IF NOT EXISTS mind_pending_effect ON effects(owner,status);
CREATE UNIQUE INDEX IF NOT EXISTS mind_effect_receipt ON effects(owner,receipt);
CREATE TABLE IF NOT EXISTS rollout (owner TEXT PRIMARY KEY, mode TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS imports (
 owner TEXT NOT NULL, migration TEXT NOT NULL, completed_at REAL NOT NULL, PRIMARY KEY(owner,migration));
CREATE TABLE IF NOT EXISTS output_claims (
 owner TEXT NOT NULL, note_id TEXT NOT NULL REFERENCES notes(id), channel TEXT NOT NULL,
 execution TEXT NOT NULL, action TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'unknown', receipt TEXT,
 PRIMARY KEY(note_id,channel), UNIQUE(owner,execution));
CREATE UNIQUE INDEX IF NOT EXISTS mind_output_receipt ON output_claims(owner,receipt);
CREATE TABLE IF NOT EXISTS board (
 owner TEXT PRIMARY KEY, version INTEGER NOT NULL, cards TEXT NOT NULL,
 editor TEXT NOT NULL, event_id TEXT NOT NULL REFERENCES events(id));
"""


def _key(value: str, size: int = 192) -> str:
    if not isinstance(value, str) or not 0 < len(value) <= size or not value.isprintable():
        raise ValueError("Invalid journal identifier")
    return value


def _stable(prefix, *parts):
    return prefix + "-" + uuid5(NAMESPACE_URL, json.dumps(parts, ensure_ascii=False)).hex


def _private_file(path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    os.fchmod(fd, 0o600)
    return os.fdopen(fd, "r+b")


def _validate_order(order):
    if not isinstance(order, list) or not all(isinstance(i, str) for i in order):
        raise ValueError("Expected a list of card IDs")
    if len(order) != len(_CARDS) or set(order) != set(_CARDS):
        raise ValueError("Order must contain every shared card exactly once")


class MindStore:
    """One character view of a journal. Other connections may append events during inference."""

    def __init__(self, path, *, clock=time.time, owner="desktop:local"):
        self.path, self.clock, self.owner = Path(path), clock, _key(owner)
        self._writer = None
        self._writer_pid = None
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with _private_file(self.path):
            pass
        with self._connection() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > 7:
                raise ValueError("This character journal needs a newer Core")
            with db:
                db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
                if "wake_paused" not in {r["name"] for r in db.execute("PRAGMA table_info(mind_state)")}:
                    db.execute("ALTER TABLE mind_state ADD COLUMN wake_paused INTEGER NOT NULL DEFAULT 0")
                if "speak" not in {r["name"] for r in db.execute("PRAGMA table_info(notes)")}:
                    db.execute("ALTER TABLE notes ADD COLUMN speak INTEGER NOT NULL DEFAULT 0")
                if version < 2 and db.execute("SELECT 1 FROM sqlite_master WHERE name='activity_claims'").fetchone():
                    db.execute("""INSERT OR IGNORE INTO output_claims(owner,note_id,channel,execution,action)
                               SELECT c.owner,c.note_id,'body',c.execution,COALESCE(n.activity,'')
                               FROM activity_claims c JOIN notes n ON n.id=c.note_id""")
                if version < 3:
                    for row in db.execute("SELECT owner,id,text FROM notes WHERE valid=1"):
                        self._index_terms(db, row["owner"], row["id"], row["text"])
                if "reviewed" not in {r["name"] for r in db.execute("PRAGMA table_info(events)")}:
                    db.execute("ALTER TABLE events ADD COLUMN reviewed INTEGER NOT NULL DEFAULT 0")
                    db.execute("""UPDATE events SET reviewed=1 WHERE seq<=
                               (SELECT consumed FROM mind_state WHERE owner=events.owner)""")
                if "revisited" not in {r["name"] for r in db.execute("PRAGMA table_info(notes)")}:
                    db.execute("ALTER TABLE notes ADD COLUMN revisited INTEGER NOT NULL DEFAULT 0")
                    # Older journals recorded actual model inputs on each note, but no quiet visits.
                    db.execute("""UPDATE notes SET revisited=1 WHERE EXISTS (
                               SELECT 1 FROM note_links l JOIN notes later ON l.note_id=later.id
                               WHERE l.owner=notes.owner AND l.source=notes.id AND later.at>=notes.revisit_at)""")
                    db.execute("""UPDATE mind_state SET next_wake=MIN(next_wake, COALESCE((
                               SELECT MIN(revisit_at) FROM notes WHERE owner=mind_state.owner
                               AND valid=1 AND revisited=0), next_wake))""")
                db.execute("""CREATE INDEX IF NOT EXISTS mind_unreviewed_events ON events(owner,seq)
                           WHERE reviewed=0 AND revoked=0""")
                db.execute("""CREATE INDEX IF NOT EXISTS mind_pending_revisit ON notes(owner,revisit_at,seq)
                           WHERE revisited=0 AND valid=1""")
                if "emotion" not in {r["name"] for r in db.execute("PRAGMA table_info(notes)")}:
                    db.execute("ALTER TABLE notes ADD COLUMN emotion TEXT NOT NULL DEFAULT 'neutral'")
                if "utterance" not in {r["name"] for r in db.execute("PRAGMA table_info(notes)")}:
                    db.execute("ALTER TABLE notes ADD COLUMN utterance TEXT")
                db.execute("PRAGMA user_version=7")
        with self._transaction() as db:
            db.execute("INSERT OR IGNORE INTO mind_state(owner) VALUES(?)", (self.owner,))
            if not db.execute("SELECT 1 FROM board WHERE owner=?", (self.owner,)).fetchone():
                self._write_board(db, 1, list(_CARDS), "seed", "initial", self.clock())

    @contextmanager
    def _connection(self):
        db = sqlite3.connect(self.path, isolation_level=None, timeout=3)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA secure_delete=ON")
            yield db
        finally:
            db.close()

    @contextmanager
    def _transaction(self, *, write=True):
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            with db:
                yield db

    def acquire_writer(self) -> bool:
        if self._writer is not None:
            if self._writer_pid == os.getpid():
                return True
            self.release_writer()  # A forked child cannot reuse its parent's decision authority.
        digest = hashlib.sha256(self.owner.encode()).hexdigest()[:24]
        handle = _private_file(self.path.with_name(f".mind-{digest}.lock"))
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            return False
        self._writer = handle
        self._writer_pid = os.getpid()
        return True

    def release_writer(self):
        if self._writer is not None:
            self._writer.close()
            self._writer = None
            self._writer_pid = None

    def import_legacy(self, path) -> int:
        """Snapshot a few verified old experiences exactly once, inside active writer ownership."""
        from .migration import legacy_history

        if self._writer_pid != os.getpid():
            raise RuntimeError("Only the decision writer can import history")
        migration = "autonomy.history.v1"
        with self._transaction() as db:
            mode = db.execute("SELECT mode FROM rollout WHERE owner=?", (self.owner,)).fetchone()
            if mode is None or mode[0] != "active":
                return 0
            now = self.clock()
            claimed = db.execute("INSERT OR IGNORE INTO imports VALUES(?,?,?)", (self.owner, migration, now))
            if not claimed.rowcount:
                return 0
            count = 0
            for source_id, kind, text, at in legacy_history(Path(path), self.owner, now):
                _, added = self._event(db, "legacy.autonomy", source_id, kind, text, "local", at)
                count += int(added)
            return count

    def switch_mode(self, mode):
        if mode not in {"active", "legacy", "shadow"}:
            raise ValueError("Unknown character mode")
        with self._transaction() as db:
            current = db.execute("SELECT mode FROM rollout WHERE owner=?", (self.owner,)).fetchone()
            if current is not None and current[0] == mode:
                return
            db.execute("INSERT OR REPLACE INTO rollout VALUES(?,?)", (self.owner, mode))
            db.execute("UPDATE effects SET status='cancelled' WHERE owner=? AND status='pending'", (self.owner,))
            # Old thoughts remain available as ideas. They cannot initiate a new desktop execution.
            db.execute("UPDATE notes SET activity=NULL,speak=0 WHERE owner=? AND (activity IS NOT NULL OR speak=1)",
                       (self.owner,))
            db.execute("UPDATE mind_state SET version=version+1,next_wake=? WHERE owner=?", (self.clock(), self.owner))

    def _event(self, db, producer, source_id, kind, text, audience, now, *, revoked=False):
        event_id = _stable("event", self.owner, producer, source_id)
        cursor = db.execute("""INSERT INTO events(owner,id,producer,source_id,kind,at,audience,text,revoked)
                            VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(owner,producer,source_id) DO NOTHING""",
                            (self.owner, event_id, producer, source_id, kind, now, audience, text, revoked))
        return event_id, bool(cursor.rowcount)

    def append_event(self, producer, source_id, kind, text="", *, audience="local", foreground=False) -> str:
        for identifier in (producer, source_id, kind):
            _key(identifier)
        if producer.startswith("mind."):
            raise ValueError("Reserved journal producer")
        if audience not in {"local", "shareable"} or not isinstance(text, str) or len(text) > 8192:
            raise ValueError("Invalid journal event")
        with self._transaction() as db:
            now = self.clock()
            ref, inserted = self._event(db, producer, source_id, kind, text, audience, now)
            if inserted and producer == "character.profile" and kind == "identity.profile":
                # A profile is replaceable configuration, not cumulative experience.
                # Preserve the journal but do not ask the model to review superseded profiles.
                db.execute("""UPDATE events SET reviewed=1 WHERE owner=? AND producer=?
                              AND kind=? AND id<>?""", (self.owner, producer, kind, ref))
            if inserted:
                db.execute("UPDATE mind_state SET version=version+?, next_wake=MIN(next_wake,?) WHERE owner=?",
                           (int(foreground), now, self.owner))
            return ref

    def _event_record(self, db, row):
        origin = None
        if row["producer"] in {"mind.board", "mind.effect"}:
            origin = db.execute("""SELECT e.note_id FROM effects e JOIN notes n ON e.note_id=n.id
                                WHERE e.owner=? AND e.receipt=? AND n.valid=1""", (self.owner, row["id"])).fetchone()
        elif row["producer"] == "mind.renderer":
            origin = db.execute("""SELECT c.note_id FROM output_claims c JOIN notes n ON c.note_id=n.id
                                WHERE c.owner=? AND c.receipt=? AND n.valid=1""", (self.owner, row["id"])).fetchone()
        return MindEvent(**{k: row[k] for k in MindEvent.model_fields if k != "links"},
                         links=[origin[0]] if origin else [])

    def research_event(self, event_id):
        with self._transaction(write=False) as db:
            row = db.execute("SELECT * FROM events WHERE owner=? AND id=? AND revoked=0",
                             (self.owner, event_id)).fetchone()
            return self._event_record(db, row) if row else None

    def reviewed_event(self, event_id):
        with self._transaction(write=False) as db:
            return db.execute("SELECT 1 FROM events WHERE owner=? AND id=? AND reviewed=1 AND revoked=0",
                              (self.owner, event_id)).fetchone() is not None

    def pause_after_input(self, source_id):
        """The foreground agent already handled this input and explicitly ended."""
        with self._transaction() as db:
            db.execute("""UPDATE events SET reviewed=1 WHERE owner=? AND producer='desktop.dialogue'
                AND source_id=? AND kind='dialogue.delivered'""", (self.owner, source_id))
            db.execute("UPDATE mind_state SET wake_paused=1,version=version+1 WHERE owner=?", (self.owner,))

    def _note_record(self, db, row):
        links = db.execute("""SELECT source FROM note_links WHERE owner=? AND note_id=? AND declared=1
                            ORDER BY rowid""", (self.owner, row["id"]))
        choice = db.execute("SELECT capability,extension FROM feature_preferences WHERE note_id=?",
                            (row["id"],)).fetchone()
        return MindNote(**{k: row[k] for k in MindNote.model_fields if k not in {"links", "speak", "feature_preference"}},
                        links=[r[0] for r in links], speak=bool(row["speak"]),
                        feature_preference=FeaturePreference(**dict(choice)) if choice else None)

    def feature_preference(self, *, extension_only=False, note_id=None) -> MindNote | None:
        with self._transaction(write=False) as db:
            row = db.execute("""SELECT n.*,p.extension FROM notes n JOIN feature_preferences p ON n.id=p.note_id
                             WHERE n.owner=? AND n.valid=1 AND (? IS NULL OR n.id=?)
                             ORDER BY n.seq DESC LIMIT 1""", (self.owner, note_id, note_id)).fetchone()
            if row is None or (extension_only and row["extension"] is None):
                return None
            return self._note_record(db, row)

    def preference_basis(self, note_id):
        """Resolve declared evidence only while both this preference and its source remain live."""
        with self._transaction(write=False) as db:
            rows = db.execute("""WITH direct AS (
                                 SELECT l.source FROM feature_preferences p JOIN notes n ON n.id=p.note_id
                                 JOIN note_links l ON l.owner=n.owner AND l.note_id=n.id
                                 WHERE n.owner=? AND n.id=? AND n.valid=1 AND l.declared=1),
                              basis AS (
                                 SELECT source FROM direct UNION
                                 SELECT l.source FROM direct d JOIN notes n ON n.id=d.source AND n.valid=1
                                 JOIN note_links l ON n.owner=l.owner AND n.id=l.note_id
                                 WHERE n.owner=? AND l.declared=1)
                              SELECT ev.* FROM events ev JOIN basis b ON ev.id=b.source
                              WHERE ev.owner=? AND ev.revoked=0 ORDER BY ev.seq DESC LIMIT 12""",
                              (self.owner, note_id, self.owner, self.owner))
            return [self._event_record(db, row) for row in rows]

    @staticmethod
    def _index_terms(db, owner, note_id, text):
        db.executemany("INSERT OR IGNORE INTO note_terms VALUES(?,?,?)",
                       ((owner, term, note_id) for term in terms(text)))

    def _matching_notes(self, db, text, limit):
        tokens = sorted(terms(text))
        if not tokens:
            return []
        slots = ",".join("?" for _ in tokens)
        return db.execute(f"""SELECT n.* FROM note_terms t JOIN notes n ON n.id=t.note_id
                           WHERE t.owner=? AND t.term IN ({slots}) AND n.valid=1
                           GROUP BY n.id ORDER BY COUNT(*) DESC,n.seq DESC LIMIT ?""",
                          (self.owner, *tokens, limit)).fetchall()

    def research_notes(self, text):
        with self._transaction(write=False) as db:
            return [self._note_record(db, row) for row in self._matching_notes(db, text, 3)]

    def research_history(self):
        with self._transaction(write=False) as db:
            return [self._event_record(db, row) for row in db.execute(
                "SELECT * FROM events WHERE owner=? AND producer='research.public' AND audience='shareable' AND revoked=0 ORDER BY seq",
                (self.owner,))]

    def _board(self, db):
        row = db.execute("SELECT * FROM board WHERE owner=?", (self.owner,)).fetchone()
        return BoardState(version=row["version"], cards=[_CARDS[i] for i in json.loads(row["cards"])],
                          last_editor=row["editor"], event_id=row["event_id"])

    def board(self) -> BoardState:
        with self._transaction(write=False) as db:
            return self._board(db)

    def board_history(self, limit=10) -> list[MindEvent]:
        with self._transaction(write=False) as db:
            rows = db.execute("""SELECT * FROM events WHERE owner=? AND producer='mind.board' AND revoked=0
                               ORDER BY seq DESC LIMIT ?""", (self.owner, min(100, max(0, limit))))
            return [self._event_record(db, r) for r in rows]

    def last_board_reason(self) -> tuple[BoardState, MindEvent | None, MindNote | None]:
        """Read the actual most recent character edit, even after newer human changes or forgetting."""
        with self._transaction(write=False) as db:
            board = self._board(db)
            receipt = db.execute("""SELECT ev.*, ef.note_id FROM effects ef JOIN events ev ON ev.id=ef.receipt
                                 WHERE ef.owner=? AND ef.capability='board.reorder' AND ef.status='completed'
                                 ORDER BY ev.seq DESC LIMIT 1""", (self.owner,)).fetchone()
            if receipt is None:
                return board, None, None
            origin = db.execute("SELECT * FROM notes WHERE owner=? AND id=? AND valid=1",
                                (self.owner, receipt["note_id"])).fetchone()
            return board, self._event_record(db, receipt), self._note_record(db, origin) if origin else None

    def _write_board(self, db, version, order, editor, change_id, now):
        detail = json.dumps({"version": version, "order": order, "editor": editor}, separators=(",", ":"))
        ref, _ = self._event(db, "mind.board", change_id, "board.edited", detail, "shareable", now)
        db.execute("""INSERT INTO board VALUES(?,?,?,?,?) ON CONFLICT(owner) DO UPDATE SET
                   version=excluded.version,cards=excluded.cards,editor=excluded.editor,event_id=excluded.event_id""",
                   (self.owner, version, json.dumps(order), editor, ref))
        db.execute("UPDATE mind_state SET version=version+1, next_wake=MIN(next_wake,?) WHERE owner=?",
                   (now, self.owner))
        return ref

    def edit_board(self, version, order, source_id) -> BoardState:
        """A repeated edit with the same source ID confirms the original operation."""
        _key(source_id, 160)
        _validate_order(order)
        if type(version) is not int or version < 1:
            raise ValueError("Invalid expected board version")
        with self._transaction() as db:
            eid = "user:" + source_id
            existing = db.execute("SELECT text FROM events WHERE owner=? AND producer='mind.board' AND source_id=?",
                                  (self.owner, eid)).fetchone()
            if existing:
                prior = json.loads(existing[0])
                if prior["version"] != version + 1 or prior["order"] != order:
                    raise ValueError("Edit ID already used")
                return self._board(db)
            current = self._board(db)
            if current.version != version:
                raise ValueError("Board changed, reload current cards")
            if [card.id for card in current.cards] == order:
                raise ValueError("No change to the board")
            self._write_board(db, version + 1, order, "user", eid, self.clock())
            return self._board(db)

    def agent_notes(self):
        """Read persistent, shareable reflections with their stable source IDs."""
        with self._transaction(write=False) as db:
            return [self._note_record(db, row) for row in db.execute(
                "SELECT * FROM notes WHERE owner=? AND valid=1 AND audience='shareable' ORDER BY seq",
                (self.owner,))]

    def snapshot(self) -> MindSnapshot:
        """Bounded evidence window, including older due and linked threads alongside new input."""
        with self._transaction(write=False) as db:
            state = db.execute("SELECT * FROM mind_state WHERE owner=?", (self.owner,)).fetchone()
            consumed = state["consumed"]
            batch = db.execute("""SELECT * FROM events WHERE owner=? AND reviewed=0 AND revoked=0
                               ORDER BY seq LIMIT 32""", (self.owner,)).fetchall()
            # Even with a long backlog the newest human observations and paired replies must be eligible this wake.
            latest = db.execute("""SELECT * FROM events WHERE owner=? AND producer='desktop.dialogue'
                                AND kind IN ('dialogue.delivered','dialogue.assistant') AND reviewed=0 AND revoked=0
                                ORDER BY seq DESC LIMIT 4""", (self.owner,)).fetchall()
            pending = {r["id"]: r for r in [*batch, *latest]}
            batch = sorted(pending.values(), key=lambda r: r["seq"])
            watermark = batch[-1]["seq"] if batch else consumed
            recent = db.execute("""SELECT * FROM events WHERE owner=? AND reviewed=1 AND revoked=0
                                 ORDER BY seq DESC LIMIT 8""", (self.owner,))
            events = {r["id"]: self._event_record(db, r) for r in recent}
            events.update({r["id"]: self._event_record(db, r) for r in batch if not r["revoked"]})
            board = self._board(db)
            if board.event_id not in events:
                row = db.execute("SELECT * FROM events WHERE owner=? AND id=? AND revoked=0",
                                 (self.owner, board.event_id)).fetchone()
                if row:
                    events[board.event_id] = self._event_record(db, row)
            profile = db.execute("""SELECT * FROM events WHERE owner=? AND producer='character.profile'
                                 AND revoked=0 ORDER BY seq DESC LIMIT 1""", (self.owner,)).fetchone()
            if profile:
                events[profile["id"]] = self._event_record(db, profile)
            due = db.execute("""SELECT * FROM notes WHERE owner=? AND valid=1 AND revisited=0 AND revisit_at<=?
                              ORDER BY revisit_at,seq LIMIT 1""", (self.owner, self.clock())).fetchone()
            notes = {due["id"]: self._note_record(db, due)} if due else {}
            followups = db.execute("""SELECT * FROM notes WHERE owner=? AND valid=1 AND revisited=0
                                      AND kind IN ('question','commitment') ORDER BY revisit_at,seq LIMIT 4""",
                                   (self.owner,)).fetchall()
            for row in followups:
                notes[row["id"]] = self._note_record(db, row)
            related = db.execute("""SELECT n.* FROM notes n JOIN note_links l ON l.source=n.id
                                  WHERE l.owner=? AND l.note_id=? AND l.declared=1 AND n.valid=1 LIMIT 4""",
                                 (self.owner, state["focus"]))
            for row in related:
                notes[row["id"]] = self._note_record(db, row)
            for row in db.execute("SELECT * FROM notes WHERE owner=? AND valid=1 ORDER BY seq DESC LIMIT 12",
                                  (self.owner,)):
                notes[row["id"]] = self._note_record(db, row)
            preference = db.execute("""SELECT n.* FROM notes n JOIN feature_preferences p ON p.note_id=n.id
                                    WHERE n.owner=? AND n.valid=1 ORDER BY n.seq DESC LIMIT 1""",
                                    (self.owner,)).fetchone()
            if preference and preference["id"] not in notes:
                notes[preference["id"]] = self._note_record(db, preference)
            # New evidence can recall a much older branch even if the recent and due windows are full.
            for row in reversed(batch):
                if not row["revoked"] and row["text"]:
                    for match in self._matching_notes(db, row["text"], 3):
                        notes[match["id"]] = self._note_record(db, match)
                    break
            if state["version"] % 5 == 0 and len(notes) >= 12:
                oldest, newest = db.execute("SELECT MIN(seq),MAX(seq) FROM notes WHERE owner=? AND valid=1",
                                            (self.owner,)).fetchone()
                cut = oldest + ((state["version"] * 2654435761) % (newest - oldest + 1))
                row = db.execute("SELECT * FROM notes WHERE owner=? AND valid=1 AND seq>=? ORDER BY seq LIMIT 1",
                                 (self.owner, cut)).fetchone()
                notes[row["id"]] = self._note_record(db, row)
            # Resolve direct references for the selected threads, including events older than the
            # recency window. Only declared, owner-scoped, still-live material is exposed.
            def references():
                return list(dict.fromkeys(ref for note in notes.values() for ref in note.links))

            refs = references()
            if refs:
                slots = ",".join("?" for _ in refs)
                for row in db.execute(f"""SELECT * FROM notes WHERE owner=? AND valid=1 AND id IN ({slots})
                                      ORDER BY seq DESC LIMIT 24""",
                                      (self.owner, *refs)):
                    if row["id"] not in notes:
                        notes[row["id"]] = self._note_record(db, row)
                # Bound the second hop to original events; never recursively expand the journal.
                refs = references()
                for offset in range(0, len(refs), 256):
                    chunk = refs[offset:offset + 256]
                    slots = ",".join("?" for _ in chunk)
                    for row in db.execute(f"SELECT * FROM events WHERE owner=? AND revoked=0 AND id IN ({slots})",
                                          (self.owner, *chunk)):
                        if row["id"] not in events:
                            events[row["id"]] = self._event_record(db, row)
            # Older configuration remains in the journal, not in cognition prompts, even
            # when linked by a historical note. No conversational sources are deleted.
            events = {key: event for key, event in events.items()
                      if event.producer != "character.profile" or (profile and key == profile["id"])}
            return MindSnapshot(owner=self.owner, version=state["version"], consumed_cursor=consumed, cursor=watermark,
                                pending_events=list(pending), revisit=due["id"] if due else None,
                                open_followups=[r["id"] for r in followups],
                                next_wake=state["next_wake"], wake_paused=bool(state["wake_paused"]),
                                focus=state["focus"], board=board,
                                events=sorted(events.values(), key=lambda e: e.seq),
                                notes=sorted(notes.values(), key=lambda n: n.at, reverse=True))

    def open_followup_records(self, limit=20):
        """Read only currently valid, unresolved questions/commitments."""
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Invalid agenda limit")
        with self._transaction(write=False) as db:
            rows = db.execute("""SELECT * FROM notes WHERE owner=? AND valid=1 AND revisited=0
              AND kind IN ('question','commitment') ORDER BY revisit_at,seq LIMIT ?""",
              (self.owner, limit)).fetchall()
            return tuple(self._note_record(db, row) for row in rows)

    def open_followup_record(self, note_id):
        """Read an individual unresolved note without exposing unrelated notes."""
        _key(note_id)
        with self._transaction(write=False) as db:
            row = db.execute("""SELECT * FROM notes WHERE owner=? AND id=? AND valid=1
              AND revisited=0 AND kind IN ('question','commitment')""",
              (self.owner, note_id)).fetchone()
            return self._note_record(db, row) if row is not None else None

    def dismiss_followup(self, note_id):
        """Close a review, not a task-completion claim; retain the source note."""
        _key(note_id)
        with self._transaction() as db:
            changed = db.execute("""UPDATE notes SET revisited=1
              WHERE owner=? AND id=? AND valid=1 AND revisited=0
              AND kind IN ('question','commitment')""", (self.owner, note_id)).rowcount
            if changed:
                # Invalidates an in-flight reflection based on the previous state.
                db.execute("""UPDATE mind_state SET version=version+1
                    WHERE owner=?""", (self.owner,))
            return bool(changed)

    def current_version(self):
        with self._transaction(write=False) as db:
            return db.execute("SELECT version FROM mind_state WHERE owner=?", (self.owner,)).fetchone()[0]

    def defer(self, until):
        if not math.isfinite(until):
            raise ValueError("Invalid wake time")
        with self._transaction() as db:
            db.execute("UPDATE mind_state SET next_wake=? WHERE owner=?", (until, self.owner))

    def _insert_note(self, db, snapshot, note, focus, now, wake, *, revisited=False):
        evidence = [*snapshot.events, *snapshot.notes]
        audience = "local" if any(ref.audience == "local" for ref in evidence) else note.audience
        db.execute("""INSERT INTO notes(owner,id,text,kind,activity,speak,utterance,at,revisit_at,audience,emotion,revisited)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (self.owner, focus, note.text, note.kind, note.activity,
                    bool(note.utterance and (self.owner == "desktop:local" or self.owner.startswith("telegram:"))) or (note.speak and audience == "shareable"),
                    note.utterance, now, wake, audience, note.emotion, int(revisited)))
        self._index_terms(db, self.owner, focus, note.text)
        # Withdrawal covers every input the model saw, even sources it did not explicitly cite.
        db.executemany("INSERT INTO note_links VALUES(?,?,?,?)",
                       ((self.owner, focus, source, int(source in note.links))
                        for source in dict.fromkeys([*note.links, *(ref.id for ref in evidence)])))
        if note.feature_preference:
            choice = note.feature_preference
            db.execute("INSERT INTO feature_preferences VALUES(?,?,?)", (focus, choice.capability, choice.extension))

    def remember_requested_preference(self, snapshot, draft):
        """A foreground answer may record its choice, without acknowledging background work or ordering effects."""
        note = draft.note
        sources = {source.id for source in [*snapshot.events, *snapshot.notes]}
        if (snapshot.owner != self.owner or not note or not note.feature_preference
                or not note.links or not set(note.links) <= sources):
            raise ValueError("A requested preference must have live evidence")
        with self._transaction() as db:
            state = db.execute("SELECT version FROM mind_state WHERE owner=?", (self.owner,)).fetchone()
            if state["version"] != snapshot.version:
                return False
            now = self.clock()
            wake = now + draft.revisit_after
            focus = _stable("note", self.owner, snapshot.version + 1)
            local = note.model_copy(update={"kind": "preference", "activity": None, "speak": False, "utterance": None, "audience": "local"})
            self._insert_note(db, snapshot, local, focus, now, wake)
            db.execute("""UPDATE mind_state SET version=version+1,focus=?,next_wake=MIN(next_wake,?)
                       WHERE owner=?""", (focus, wake, self.owner))
            return True

    def commit(self, snapshot: MindSnapshot, draft: ThoughtDraft) -> bool:
        """Accept only the evidence sent to this model. Persist note, intention and wake atomically."""
        draft = ThoughtDraft.model_validate(draft)
        if snapshot.owner != self.owner:
            raise ValueError("Cross-owner snapshot")
        evidence = {ref.id: ref for ref in [*snapshot.events, *snapshot.notes]}
        if draft.note and set(draft.note.links).difference(evidence):
            raise ValueError("Note references evidence outside this decision")
        if draft.revisit_action == "keep":
            due = evidence.get(snapshot.revisit)
            if (not isinstance(due, MindNote) or due.kind not in {"question", "commitment"}
                    or due.revisit_at > self.clock()):
                raise ValueError("Only a due open question or commitment can be retained")
        if draft.intent:
            _validate_order(draft.intent.order)
            if draft.intent.version != snapshot.board.version:
                raise ValueError("Proposal used an unseen board version")
            if draft.intent.order == [card.id for card in snapshot.board.cards]:
                raise ValueError("Proposed order is already displayed")
        with self._transaction() as db:
            state = db.execute("SELECT * FROM mind_state WHERE owner=?", (self.owner,)).fetchone()
            if snapshot.version != state["version"] or snapshot.consumed_cursor != state["consumed"]:
                return False
            now = self.clock()
            wake = now + (max(300., draft.revisit_after) if draft.revisit_action == "keep" else draft.revisit_after)
            focus = state["focus"]
            if draft.note:
                note = draft.note
                focus = _stable("note", self.owner, state["version"] + 1)
                # Closing a due revisit without new input or a new open question/commitment
                # records a concluding reflection without scheduling another revisit loop.
                closing_reflection = (
                    snapshot.revisit in evidence
                    and draft.revisit_action == "close"
                    and not snapshot.pending_events
                    and note.kind not in {"question", "commitment"}
                    and draft.intent is None
                    and draft.sandbox_command is None
                )
                self._insert_note(db, snapshot, note, focus, now, wake, revisited=closing_reflection)
                if draft.intent:
                    eid = _stable("effect", self.owner, focus)
                    mode = db.execute("SELECT mode FROM rollout WHERE owner=?", (self.owner,)).fetchone()
                    status = "pending" if mode is None or mode[0] == "active" else "hypothetical"
                    db.execute("INSERT INTO effects VALUES(?,?,?,?,?,?,NULL)",
                               (eid, self.owner, focus, draft.intent.capability, draft.intent.model_dump_json(), status))
            elif focus:
                # Silence supersedes a line that is still waiting for permission to start.
                db.execute("""UPDATE notes SET speak=0 WHERE owner=? AND id=? AND speak=1 AND NOT EXISTS
                           (SELECT 1 FROM output_claims WHERE owner=? AND note_id=? AND channel='speech')""",
                           (self.owner, focus, self.owner, focus))
            # Sparse acknowledgement lets new corrections pass older queued events without
            # checkpointing anything the model never received.
            pending = set(snapshot.pending_events)
            db.executemany("UPDATE events SET reviewed=1 WHERE owner=? AND id=? AND revoked=0",
                           ((self.owner, e.id) for e in snapshot.events if e.id in pending))
            if snapshot.revisit in evidence:
                if draft.revisit_action == "keep":
                    # Schedule the same question again without pretending progress or
                    # creating duplicate notes. At least five minutes between reviews.
                    db.execute("""UPDATE notes SET revisit_at=? WHERE owner=? AND id=? AND valid=1
                                  AND revisited=0 AND revisit_at<=?""",
                               (now + max(300., draft.revisit_after), self.owner, snapshot.revisit, now))
                else:
                    db.execute("UPDATE notes SET revisited=1 WHERE owner=? AND id=? AND revisit_at<=?",
                               (self.owner, snapshot.revisit, now))
            earliest = db.execute("""SELECT MIN(revisit_at) FROM notes WHERE owner=? AND valid=1 AND revisited=0""",
                                  (self.owner,)).fetchone()[0]
            if earliest is not None:
                wake = min(wake, earliest)
            remaining = db.execute("SELECT MIN(seq) FROM events WHERE owner=? AND reviewed=0 AND revoked=0",
                                   (self.owner,)).fetchone()[0]
            if remaining is not None:
                wake = min(wake, now)
                consumed = remaining - 1
            else:
                consumed = max(state["consumed"], snapshot.cursor)
            db.execute("UPDATE mind_state SET version=version+1,focus=?,consumed=?,next_wake=?,wake_paused=? WHERE owner=?",
                       (focus, consumed, wake, int(draft.end_wake), self.owner))
            return True

    def apply_board_effects(self) -> int:
        """A process crash commits both the visible edit and its receipt, or neither."""
        with self._transaction() as db:
            rows = db.execute("SELECT * FROM effects WHERE owner=? AND status='pending' ORDER BY rowid LIMIT 32",
                              (self.owner,)).fetchall()
            for effect in rows:
                intent = ActionIntent.model_validate_json(effect["parameters"])
                now = self.clock()
                if self._board(db).version == intent.version:
                    receipt = self._write_board(db, intent.version + 1, intent.order, "angela", effect["id"], now)
                    status = "completed"
                else:
                    status = "conflict"
                    receipt, _ = self._event(db, "mind.effect", effect["id"], "board.conflict",
                                             "The board changed before the proposed edit.", "shareable", now)
                    db.execute("UPDATE mind_state SET version=version+1,next_wake=MIN(next_wake,?) WHERE owner=?",
                               (now, self.owner))
                db.execute("UPDATE effects SET status=?,receipt=? WHERE owner=? AND id=?",
                           (status, receipt, self.owner, effect["id"]))
            return len(rows)

    def revoke(self, producer, source_id):
        """Erase source text and all direct/transitive derivatives; tombstone even if delivery is late."""
        _key(producer)
        _key(source_id)
        if producer.startswith("mind."):
            raise ValueError("Board receipts belong to the shared artwork")
        with self._transaction() as db:
            now = self.clock()
            prior = db.execute("SELECT revoked FROM events WHERE owner=? AND producer=? AND source_id=?",
                               (self.owner, producer, source_id)).fetchone()
            if prior and prior[0]:
                return
            root, _ = self._event(db, producer, source_id, "source.revoked", "", "local", now, revoked=True)
            db.execute("UPDATE events SET text='',revoked=1 WHERE owner=? AND id=?", (self.owner, root))
            self._invalidate(db, now, "SELECT ?", (root,))

    def revoke_producer(self, producer):
        """Retract a consent-scoped source in one transaction, including uncited private influences."""
        _key(producer)
        if producer.startswith("mind."):
            raise ValueError("Cannot revoke the shared artwork journal")
        with self._transaction() as db:
            roots = db.execute("UPDATE events SET text='',revoked=1 WHERE owner=? AND producer=? AND revoked=0",
                               (self.owner, producer))
            if roots.rowcount:
                self._invalidate(db, self.clock(), "SELECT id FROM events WHERE owner=? AND producer=?",
                                 (self.owner, producer))

    def _invalidate(self, db, now, root_query, root_args):
        # Each caller supplies a fixed SELECT and bound parameters. Recursive links form a DAG.
        db.execute("CREATE TEMP TABLE invalid_notes(id TEXT PRIMARY KEY)")
        db.execute(f"""INSERT INTO invalid_notes WITH RECURSIVE affected(id) AS (
                   SELECT note_id FROM note_links WHERE owner=? AND source IN ({root_query})
                   UNION SELECT l.note_id FROM note_links l JOIN affected a ON l.source=a.id WHERE l.owner=?
                   ) SELECT id FROM affected""", (self.owner, *root_args, self.owner))
        db.execute("""UPDATE notes SET text='',activity=NULL,speak=0,utterance=NULL,emotion='neutral',valid=0
                   WHERE owner=? AND id IN (SELECT id FROM invalid_notes)""", (self.owner,))
        db.execute("DELETE FROM note_terms WHERE owner=? AND note_id IN (SELECT id FROM invalid_notes)", (self.owner,))
        db.execute("DELETE FROM feature_preferences WHERE note_id IN (SELECT id FROM invalid_notes)")
        db.execute("""UPDATE effects SET parameters='{}',status=CASE WHEN status='pending' THEN 'revoked' ELSE status END
                   WHERE owner=? AND note_id IN (SELECT id FROM invalid_notes)""", (self.owner,))
        db.execute("""UPDATE mind_state SET version=version+1,next_wake=MIN(next_wake,?),
                   focus=CASE WHEN focus IN (SELECT id FROM invalid_notes) THEN NULL ELSE focus END WHERE owner=?""",
                   (now, self.owner))

    def _presentable(self, db, channel, *, unclaimed):
        now = self.clock()
        return db.execute("""SELECT n.* FROM notes n JOIN mind_state m ON m.owner=n.owner AND m.focus=n.id
                          WHERE n.owner=? AND n.valid=1 AND n.at BETWEEN ? AND ?
                          AND ((?='body' AND n.activity IS NOT NULL)
                               OR (?='speech' AND n.speak=1 AND (n.audience='shareable' OR (n.utterance IS NOT NULL AND (n.owner='desktop:local' OR n.owner LIKE 'telegram:%')))))
                          AND (?=0 OR NOT EXISTS (SELECT 1 FROM output_claims c WHERE c.note_id=n.id AND c.channel=?))
                          AND NOT EXISTS (SELECT 1 FROM rollout r WHERE r.owner=n.owner AND r.mode!='active')""",
                          (self.owner, now - 600, now, channel, channel, unclaimed, channel)).fetchone()

    def _next_output(self, channel):
        with self._transaction(write=False) as db:
            row = self._presentable(db, channel, unclaimed=True)
            return self._note_record(db, row) if row else None

    def presentation_note(self) -> MindNote | None:
        return self._next_output("body")

    def remote_text_allowed(self, note_id):
        """For remote text, all transitive sources must be ordinary dialogue/profile.
        A private screen or renderer observation must not be forwarded to Telegram.
        """
        with self._transaction(write=False) as db:
            invalid = db.execute("""
                WITH RECURSIVE ancestors(id) AS (
                    SELECT source FROM note_links WHERE owner=? AND note_id=?
                    UNION SELECT l.source FROM note_links l JOIN ancestors a ON l.note_id=a.id WHERE l.owner=?
                )
                SELECT 1 FROM ancestors a
                LEFT JOIN events e ON e.owner=? AND e.id=a.id
                LEFT JOIN notes n ON n.owner=? AND n.id=a.id
                WHERE (e.id IS NULL AND n.id IS NULL) OR (n.id IS NOT NULL AND n.valid=0)
                   OR (e.id IS NOT NULL AND (e.revoked=1 OR NOT (
                    e.producer IN ('desktop.dialogue','character.profile','sandbox.gateway')
                    OR (e.producer IN ('research.public','schedule.self') AND e.audience='shareable')
                    OR (e.producer='mind.board' AND e.source_id='initial')
                    OR (e.producer='mind.renderer' AND e.kind='speech.result')
                   ))) LIMIT 1
            """, (self.owner, note_id, self.owner, self.owner, self.owner)).fetchone()
            return invalid is None

    def speech_note(self) -> MindNote | None:
        return self._next_output("speech")

    def speech_current(self, note_id) -> bool:
        """Recheck consent, scope, focus and age at the actual audio boundary, after synthesis."""
        with self._transaction(write=False) as db:
            row = self._presentable(db, "speech", unclaimed=False)
            if row is None or row["id"] != note_id:
                return False
            ended = db.execute("""SELECT 1 FROM output_claims WHERE owner=? AND note_id=? AND channel='speech'
                               AND status!='unknown'""", (self.owner, note_id)).fetchone()
            return ended is None

    def claim_activity(self, note_id, execution_id) -> bool:
        return self._claim_output(note_id, execution_id, "body")

    def claim_speech(self, note_id, execution_id) -> bool:
        return self._claim_output(note_id, execution_id, "speech")

    def _claim_output(self, note_id, execution_id, channel) -> bool:
        """An unconfirmed dispatch stays unknown across restart and can never be replayed."""
        _key(note_id)
        _key(execution_id)
        with self._transaction() as db:
            row = self._presentable(db, channel, unclaimed=True)
            if row is None or row["id"] != note_id:
                return False
            action = row["activity"] if channel == "body" else "speak"
            inserted = db.execute("""INSERT OR IGNORE INTO output_claims(owner,note_id,channel,execution,action)
                                  VALUES(?,?,?,?,?)""", (self.owner, note_id, channel, execution_id, action))
            return bool(inserted.rowcount)

    def execution_status(self, execution_id):
        with self._transaction(write=False) as db:
            row = db.execute("SELECT status FROM output_claims WHERE owner=? AND execution=?",
                             (self.owner, execution_id)).fetchone()
            return row[0] if row else None

    def record_execution_result(self, execution_id, action, status, *, channel="body") -> bool:
        """The authenticated renderer supplies the outcome. Never recover a revoked author's text."""
        if channel not in {"body", "speech"} or status not in {"completed", "failed", "interrupted", "unavailable"}:
            return False
        with self._transaction() as db:
            claim = db.execute("""SELECT c.status,n.valid FROM output_claims c JOIN notes n ON n.id=c.note_id
                               WHERE c.owner=? AND c.execution=? AND c.channel=? AND c.action=?""",
                               (self.owner, execution_id, channel, action)).fetchone()
            if claim is None or claim["status"] != "unknown":
                return False
            receipt = None
            now = self.clock()
            if claim["valid"]:
                receipt, _ = self._event(db, "mind.renderer", execution_id, channel + ".result",
                                         f"{action}: {status}", "local", now)
                if channel == "speech" and status == "completed":
                    # Keep the confirmed words available at the next wake. Hearing her own line
                    # is not a new turn and must not immediately consume the next decision.
                    db.execute("UPDATE events SET reviewed=1 WHERE owner=? AND id=?", (self.owner, receipt))
                else:
                    db.execute("UPDATE mind_state SET next_wake=MIN(next_wake,?) WHERE owner=?", (now, self.owner))
            db.execute("UPDATE output_claims SET status=?,receipt=? WHERE owner=? AND execution=?",
                       (status, receipt, self.owner, execution_id))
            return True

    def recent_shared_speech(self):
        """Resolve the most recent completed playback to its currently shareable source."""
        now = self.clock()
        with self._transaction(write=False) as db:
            row = db.execute("""SELECT c.execution AS id, e.at, COALESCE(n.utterance,n.text) AS text, n.valid, n.audience
                             FROM events e JOIN output_claims c ON c.owner=e.owner AND c.receipt=e.id
                             JOIN notes n ON n.owner=c.owner AND n.id=c.note_id
                             WHERE e.owner=? AND e.producer='mind.renderer' AND e.kind='speech.result'
                             AND c.execution=e.source_id AND c.channel='speech' AND c.action='speak'
                             AND c.status='completed' AND e.revoked=0 AND e.at BETWEEN ? AND ?
                             ORDER BY e.seq DESC LIMIT 1""", (self.owner, now - 600, now)).fetchone()
            # If the latest utterance was withdrawn, an older line isn't what the user just heard.
            if row and row["valid"] and row["audience"] == "shareable":
                return {key: row[key] for key in ("id", "at", "text")}
            return None

    def recent_remote_speech(self):
        """Resolve the most recent completed speech safe to reuse on remote surfaces (no screen observations)."""
        now = self.clock()
        with self._transaction(write=False) as db:
            row = db.execute("""SELECT c.execution AS id, c.note_id, e.at, COALESCE(n.utterance,n.text) AS text, n.valid
                             FROM events e JOIN output_claims c ON c.owner=e.owner AND c.receipt=e.id
                             JOIN notes n ON n.owner=c.owner AND n.id=c.note_id
                             WHERE e.owner=? AND e.producer='mind.renderer' AND e.kind='speech.result'
                             AND c.execution=e.source_id AND c.channel='speech' AND c.action='speak'
                             AND c.status='completed' AND e.revoked=0 AND e.at BETWEEN ? AND ?
                             ORDER BY e.seq DESC LIMIT 1""", (self.owner, now - 3600, now)).fetchone()
        if row and row["valid"] and self.remote_text_allowed(row["note_id"]):
            return {key: row[key] for key in ("id", "at", "text")}
        return None
