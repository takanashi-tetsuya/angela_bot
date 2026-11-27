"""Durable, owner-scoped activity, observations, call budgets and verified receipts."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from packages.protocol.contracts.presentation import AVATAR_EMOTIONS
from .behavior import GOALS
from .model import ACTIONS, ATTENTION, Decision, Settings


_SCHEMA = """
CREATE TABLE IF NOT EXISTS screen_scopes (owner TEXT PRIMARY KEY, options TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS spontaneous (owner TEXT PRIMARY KEY, intent TEXT NOT NULL, at REAL NOT NULL,
 receipt TEXT NOT NULL DEFAULT '{}');
CREATE TABLE IF NOT EXISTS state (
 owner TEXT PRIMARY KEY, goal TEXT NOT NULL DEFAULT '', activity TEXT NOT NULL DEFAULT 'idle',
 attention TEXT NOT NULL DEFAULT 'self', settings TEXT NOT NULL DEFAULT '{}', reflection TEXT,
 goal_source TEXT NOT NULL DEFAULT 'unspecified');
CREATE TABLE IF NOT EXISTS presentation (
 owner TEXT PRIMARY KEY, interaction_at REAL NOT NULL, emotion TEXT NOT NULL, intensity REAL NOT NULL, revision INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS plans (
 owner TEXT NOT NULL, day TEXT NOT NULL, id TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(owner,day));
CREATE TABLE IF NOT EXISTS actions (
 owner TEXT NOT NULL, id TEXT NOT NULL, action TEXT NOT NULL, started REAL NOT NULL, ended REAL,
 status TEXT NOT NULL DEFAULT 'running', context TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
 verified INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(owner,id));
CREATE UNIQUE INDEX IF NOT EXISTS single_action ON actions(owner) WHERE status='running';
CREATE TABLE IF NOT EXISTS events (
 id INTEGER PRIMARY KEY, owner TEXT NOT NULL, at REAL NOT NULL, kind TEXT NOT NULL, data TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS event_owner ON events(owner,id);
CREATE TABLE IF NOT EXISTS signals (
 owner TEXT NOT NULL, kind TEXT NOT NULL, at REAL NOT NULL, count INTEGER NOT NULL, data TEXT NOT NULL,
 revision INTEGER NOT NULL, PRIMARY KEY(owner,kind));
CREATE TABLE IF NOT EXISTS intents (
 owner TEXT NOT NULL, action TEXT NOT NULL, at REAL NOT NULL, expires REAL NOT NULL, decision TEXT NOT NULL,
 PRIMARY KEY(owner,action));
CREATE TABLE IF NOT EXISTS calls (
 owner TEXT NOT NULL, day TEXT NOT NULL, count INTEGER NOT NULL, last REAL NOT NULL,
 retry_at REAL NOT NULL, failures INTEGER NOT NULL, lease_until REAL NOT NULL DEFAULT 0, token TEXT, PRIMARY KEY(owner,day));
CREATE TABLE IF NOT EXISTS experience (
 owner TEXT NOT NULL, behavior TEXT NOT NULL, receipt TEXT NOT NULL, delivered INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(owner,behavior));
CREATE TABLE IF NOT EXISTS projection_cursor (owner TEXT PRIMARY KEY, seq INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS task_receipts (
 owner TEXT NOT NULL, execution TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(owner,execution));
"""


def _json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _bounded(value, limit):
    if not isinstance(value, str) or len(value) > limit or any(not c.isprintable() for c in value):
        raise ValueError("Invalid desktop state value")
    return value


def _identifier(value, limit=100):
    if not isinstance(value, str) or not value or len(value) > limit or not all(
            c.isascii() and (c.isalnum() or c in "-_.:") for c in value):
        raise ValueError("Invalid identifier")
    return value


def _digest(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


_PRESENTATION_EVENTS = ("user.interaction", "psychology.emotion", "psychology.revision")


def _apply_presentation(view, kind, data, at):
    if kind == "user.interaction":
        view["interaction_at"] = at
    elif kind == "psychology.emotion":
        if data.get("emotion") not in AVATAR_EMOTIONS:
            return False
        strength = data.get("intensity", 0.3)
        if type(strength) not in (int, float) or not math.isfinite(strength) or not 0 <= strength <= 1:
            return False
        view.update(emotion=data["emotion"], intensity=float(strength))
    elif kind == "psychology.revision":
        revision = data.get("revision")
        if type(revision) is not int or not 0 <= revision < 2**63:
            return False
        view["revision"] = revision
    return True


def read_presentation(db, owner):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='presentation'").fetchone():
        row = db.execute("SELECT interaction_at,emotion,intensity,revision FROM presentation WHERE owner=?",
                         (owner,)).fetchone()
        if row:
            return dict(row)
    view = {"interaction_at":0.0, "emotion":"neutral", "intensity":0.3, "revision":0}
    rows = db.execute("""SELECT at,kind,data FROM events WHERE owner=? AND kind IN (?,?,?)
                         ORDER BY id""", (owner, *_PRESENTATION_EVENTS))
    for row in rows:
        _apply_presentation(view, row["kind"], json.loads(row["data"]), row["at"])
    return view


def _save_presentation(db, owner, view):
    db.execute("INSERT OR REPLACE INTO presentation VALUES(?,?,?,?,?)",
               (owner, view["interaction_at"], view["emotion"], view["intensity"], view["revision"]))


def read_events(db, owner, limit):
    rows = db.execute("SELECT at,kind,data FROM events WHERE owner=? ORDER BY id DESC LIMIT ?", (owner, limit))
    return [dict(r, data=json.loads(r["data"])) for r in rows]


def read_snapshot(db, owner, now, *, history_limit=32, event_limit=24):
    """Project one consistent snapshot from a connection owned by the runtime or read-only CLI."""
    row = db.execute("SELECT * FROM state WHERE owner=?", (owner,)).fetchone()
    if row is None:
        raise ValueError("尚無這個桌寵的自主狀態")
    history = db.execute("""SELECT id,action,started AS at,ended,status,verified,detail FROM actions
                            WHERE owner=? ORDER BY rowid DESC LIMIT ?""", (owner, history_limit))
    pending = db.execute("SELECT decision FROM intents WHERE owner=? AND expires>? ORDER BY at DESC", (owner, now))
    day = datetime.fromtimestamp(now).astimezone().date().isoformat()
    plan = db.execute("SELECT body FROM plans WHERE owner=? AND day=?", (owner, day)).fetchone()
    return {"plan": json.loads(plan[0]) if plan else None, "current_goal": row["goal"], "current_activity": row["activity"],
            "attention_target": row["attention"], "pending_intentions": [json.loads(r[0]) for r in pending],
            "recent_observations": read_events(db, owner, event_limit),
            "last_reflection": json.loads(row["reflection"]) if row["reflection"] else None,
            "action_history": [dict(r, verified=bool(r["verified"])) for r in history]}


class AutonomyStore:
    def __init__(self, path, *, clock=time.time):
        self.path, self.clock = Path(path), clock
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path.touch(mode=0o600, exist_ok=True)
        with self._db() as db:
            db.executescript(_SCHEMA)
            if "receipt" not in {r["name"] for r in db.execute("PRAGMA table_info(spontaneous)")}:
                db.execute("ALTER TABLE spontaneous ADD COLUMN receipt TEXT NOT NULL DEFAULT '{}'")
            # executescript commits the surrounding transaction before running its DDL.
            db.execute("BEGIN IMMEDIATE")
            for row in db.execute("SELECT owner FROM state WHERE owner NOT IN (SELECT owner FROM presentation)").fetchall():
                _save_presentation(db, row["owner"], read_presentation(db, row["owner"]))
            if "goal_source" not in {r["name"] for r in db.execute("PRAGMA table_info(state)")}:
                db.execute("ALTER TABLE state ADD COLUMN goal_source TEXT NOT NULL DEFAULT 'unspecified'")
            if "lease_until" not in {r["name"] for r in db.execute("PRAGMA table_info(calls)")}:
                db.execute("ALTER TABLE calls ADD COLUMN lease_until REAL NOT NULL DEFAULT 0")
                db.execute("ALTER TABLE calls ADD COLUMN token TEXT")

    @contextmanager
    def _db(self, owner=None):
        db = sqlite3.connect(self.path, timeout=3)
        db.row_factory = sqlite3.Row
        try:
            with db:
                db.execute("BEGIN IMMEDIATE")
                if owner is not None:
                    db.execute("INSERT OR IGNORE INTO state(owner) VALUES(?)", (_identifier(owner),))
                yield db
        finally:
            db.close()

    def _event(self, db, owner, kind, data):
        encoded = _json(data)
        if len(encoded.encode()) > 4096:
            raise ValueError("Desktop event is too large")
        at = self.clock()
        if kind in _PRESENTATION_EVENTS:
            view = read_presentation(db, owner)
            if not _apply_presentation(view, kind, data, at):
                raise ValueError("Invalid presentation measurement")
            _save_presentation(db, owner, view)
        db.execute("INSERT INTO events(owner,at,kind,data) VALUES(?,?,?,?)",
                   (owner, at, _identifier(kind), encoded))
        db.execute("""DELETE FROM events WHERE owner=? AND id <= (
                   SELECT id FROM events WHERE owner=? ORDER BY id DESC LIMIT 1 OFFSET 256)""", (owner,owner))

    def log_event(self, owner, kind, *, data=None):
        with self._db(owner) as db:
            self._event(db, owner, kind, data or {})
            if kind == "speech.result" and data and data.get("status") == "completed":
                receipt = {"id":_identifier(data["id"]), "text":_bounded(data.get("text",""), 128)}
                db.execute("INSERT OR REPLACE INTO spontaneous VALUES(?,?,?,?)",
                           (owner, _identifier(data["intent"]), self.clock(), _json(receipt)))

    def last_spontaneous(self, owner):
        with self._db(owner) as db:
            row = db.execute("SELECT intent,at,receipt FROM spontaneous WHERE owner=?", (owner,)).fetchone()
            return {"intent":row["intent"], "at":row["at"], **json.loads(row["receipt"])} if row else None

    def screen_scope(self, owner, options=None):
        """Keep the user's exclusions, never the grant or a portal restore token."""
        with self._db(owner) as db:
            if options is not None:
                db.execute("INSERT OR REPLACE INTO screen_scopes VALUES(?,?)", (owner, _json(options)))
            row = db.execute("SELECT options FROM screen_scopes WHERE owner=?", (owner,)).fetchone()
            return json.loads(row[0]) if row else {"source":"window","region":[0.,0.,1.,1.],"excluded_apps":[]}

    def _day(self):
        return datetime.fromtimestamp(self.clock()).astimezone().date().isoformat()

    def plan(self, owner, capabilities):
        """Local daily routine. Each stage waits for a matching renderer receipt."""
        caps = set(capabilities).intersection(ACTIONS)
        # If the window cannot walk, stretching is an appropriate movement substitute.
        stages = (("observe", ("observe",)), ("move", ("walk", "stretch")), ("rest", ("rest", "sit", "idle")))
        day = self._day()
        with self._db(owner) as db:
            row = db.execute("SELECT body FROM plans WHERE owner=? AND day=?", (owner,day)).fetchone()
            plan = json.loads(row[0]) if row else None
            if plan is None:
                if not caps:
                    return None
                milestones = []
                for phase, options in stages:
                    action = next((a for a in options if a in caps), None)
                    if action:
                        milestones.append({"phase":phase, "action":action, "status":"pending",
                                           "execution_id":None, "completed_at":None})
                plan = {"id":str(uuid4()), "day":day, "status":"active", "next_action":None,
                        "milestones":milestones}
            step = next((s for s in plan["milestones"] if s["status"] == "pending"), None)
            if step:
                options = dict(stages)[step["phase"]]
                action = step["action"] if step["action"] in caps else next((a for a in options if a in caps), None)
                if action:
                    step["action"] = action
                plan.update(next_action=action, status="active" if action else "waiting_for_capability")
            if not row or plan != json.loads(row[0]):
                db.execute("INSERT OR REPLACE INTO plans VALUES(?,?,?,?)", (owner,day,plan["id"],_json(plan)))
                if not row:
                    self._event(db, owner, "plan.created", {"plan_id":plan["id"], "day":day})
            return plan

    def _advance_plan(self, db, owner, context, action, execution_id, at):
        plan_id = context.get("plan_id")
        if not plan_id:
            return
        record = db.execute("SELECT body FROM plans WHERE owner=? AND id=?", (owner,plan_id)).fetchone()
        if not record:
            return
        plan = json.loads(record[0])
        step = next((s for s in plan["milestones"] if s["status"] == "pending"), None)
        if not step or step["phase"] != context.get("plan_phase") or action != step["action"]:
            return
        step.update(status="completed", execution_id=execution_id, completed_at=at)
        remaining = next((s for s in plan["milestones"] if s["status"] == "pending"), None)
        plan.update(next_action=remaining["action"] if remaining else None, status="active" if remaining else "completed")
        db.execute("UPDATE plans SET body=? WHERE owner=? AND id=?", (_json(plan),owner,plan_id))
        self._event(db, owner, "plan.checkpoint", {"plan_id":plan_id,"phase":step["phase"],"execution_id":execution_id})

    def snapshot(self, owner="desktop:local"):
        with self._db(owner) as db:
            return read_snapshot(db, owner, self.clock())

    def presentation_context(self, owner):
        with self._db(owner) as db:
            return read_presentation(db, owner)

    def get_settings(self, owner):
        with self._db(owner) as db:
            body = db.execute("SELECT settings FROM state WHERE owner=?", (owner,)).fetchone()[0]
            return Settings.model_validate_json(body).model_dump()

    def set_settings(self, owner, **fields):
        with self._db(owner) as db:
            body = db.execute("SELECT settings FROM state WHERE owner=?", (owner,)).fetchone()[0]
            obj = Settings.model_validate(dict(json.loads(body), **fields))
            db.execute("UPDATE state SET settings=? WHERE owner=?", (obj.model_dump_json(), owner))
            self._event(db, owner, "settings.changed", {"fields": sorted(fields)})
            return obj.model_dump()

    def update(self, owner, *, goal=None, activity=None, attention=None):
        if attention is not None and attention not in ATTENTION:
            raise ValueError("Unknown attention target")
        with self._db(owner) as db:
            db.execute("""UPDATE state SET goal=coalesce(?,goal),activity=coalesce(?,activity),
                          attention=coalesce(?,attention),goal_source=coalesce(?,goal_source) WHERE owner=?""",
                       (_bounded(goal,120) if goal is not None else None,
                        _identifier(activity) if activity is not None else None, attention,
                        "unspecified" if goal is not None else None, owner))

    def _intend(self, db, owner, decision):
        now = self.clock()
        db.execute("INSERT OR REPLACE INTO intents VALUES(?,?,?,?,?)", (
            owner, decision.action, now, now + decision.next_evaluation, decision.model_dump_json()))

    def intend(self, owner, decision: Decision):
        with self._db(owner) as db:
            self._intend(db, owner, decision)

    def discard_intentions(self, owner):
        """Interrupt short-lived suggestions without losing the durable daily plan."""
        with self._db(owner) as db:
            return db.execute("DELETE FROM intents WHERE owner=?", (owner,)).rowcount

    def start_action(self, owner, action, *, execution_id=None, context=None, follow_plan=True):
        if action not in ACTIONS:
            raise ValueError("Unknown autonomous action")
        execution_id = _identifier(execution_id) if execution_id is not None else str(uuid4())
        context = dict(context or {})
        context.pop("plan_id", None)
        context.pop("plan_phase", None)
        encoded = _json(context)
        if len(encoded.encode()) > 4096:
            raise ValueError("Action context too large")
        with self._db(owner) as db:
            if db.execute("SELECT 1 FROM actions WHERE owner=? AND (id=? OR status='running')",
                          (owner, execution_id)).fetchone():
                return None
            row = db.execute("SELECT body FROM plans WHERE owner=? AND day=?", (owner,self._day())).fetchone()
            if row and follow_plan:
                plan = json.loads(row[0])
                if plan["next_action"] == action:
                    step = next(s for s in plan["milestones"] if s["status"] == "pending")
                    context.update(plan_id=plan["id"], plan_phase=step["phase"])
                    encoded = _json(context)
            db.execute("INSERT INTO actions(owner,id,action,started,context) VALUES(?,?,?,?,?)",
                       (owner, execution_id, action, self.clock(), encoded))
            intent = db.execute("SELECT decision FROM intents WHERE owner=? AND action=? AND expires>?",
                                (owner, action, self.clock())).fetchone()
            source = None
            if "goal" in context:
                source = "local" if context["goal"] in GOALS else "unspecified"
                if intent and json.loads(intent[0])["goal"] == context["goal"]:
                    source = "model_proposal"
            db.execute("DELETE FROM intents WHERE owner=? AND action=?", (owner, action))
            attention = context.get("attention")
            db.execute("UPDATE state SET activity=?,goal=coalesce(?,goal),attention=coalesce(?,attention),goal_source=coalesce(?,goal_source) WHERE owner=?",
                       (action, _bounded(context["goal"],120) if "goal" in context else None,
                        attention if attention in ATTENTION else None, source, owner))
            self._event(db, owner, "action.started", {"action": action, "execution_id": execution_id})
        return execution_id

    def finish_action(self, owner, execution_id, status, *, detail="", verified=False):
        if status not in {"completed", "cancelled", "failed", "interrupted", "unavailable"} or type(verified) is not bool:
            raise ValueError("Unknown action result")
        with self._db(owner) as db:
            row = db.execute("SELECT * FROM actions WHERE owner=? AND id=? AND status='running'",
                             (owner, execution_id)).fetchone()
            if row is None:
                return False
            at, action = self.clock(), row["action"]
            verified = verified and status == "completed"
            db.execute("UPDATE actions SET status=?,ended=?,detail=?,verified=? WHERE owner=? AND id=?",
                       (status, at, _bounded(detail,180), verified, owner, execution_id))
            db.execute("UPDATE state SET activity='idle' WHERE owner=?", (owner,))
            fact = {"action": action, "execution_id": execution_id, "status": status, "verified": verified}
            self._event(db, owner, "action." + status, fact)
            if verified:
                context = json.loads(row["context"])
                self._advance_plan(db, owner, context, action, execution_id, at)
                attention = context.get("attention")
                reflection = dict(fact, source="desktop.renderer", observed_at=at)
                if attention in ATTENTION:
                    reflection["attention"] = attention
                db.execute("UPDATE state SET reflection=? WHERE owner=?", (_json(reflection), owner))
                if action != "idle" and attention in ATTENTION:
                    receipt = {"note_id": _digest([owner, execution_id]), "task_id": "desktop-motion",
                               "observed_at": datetime.fromtimestamp(at, timezone.utc).isoformat(),
                               "tool": "renderer." + action, "source": "desktop:" + attention,
                               "trust": "renderer_receipt", "digest": _digest(reflection)}
                    db.execute("INSERT OR IGNORE INTO experience(owner,behavior,receipt) VALUES(?,?,?)",
                               (owner, action + ":" + attention, _json(receipt)))
        return True

    def record_skill(self, owner, event, data):
        """Only the local planner invokes this after matching the active renderer receipt."""
        from services.perception.attention import SKILLS
        if data.get("skill") not in SKILLS:
            raise ValueError("Unknown embodied skill")
        with self._db(owner) as db:
            self._event(db, owner, event, data)
            if event != "skill.completed":
                return
            at = self.clock()
            fact = {"source":"desktop.renderer", "skill":data["skill"], "execution_id":data["id"],
                    "verified":True, "observed_at":at}
            db.execute("UPDATE state SET reflection=? WHERE owner=?", (_json(fact),owner))
            receipt = {"note_id":_digest([owner,data["id"]]), "task_id":"desktop-exploration",
                       "observed_at":datetime.fromtimestamp(at,timezone.utc).isoformat(),
                       "tool":"renderer."+data["skill"], "source":"desktop:skill",
                       "trust":"renderer_receipt", "digest":_digest(fact)}
            db.execute("INSERT OR IGNORE INTO experience(owner,behavior,receipt) VALUES(?,?,?)",
                       (owner, "skill:"+data["skill"], _json(receipt)))

    def recover(self, owner):
        with self._db(owner) as db:
            ids = db.execute("SELECT id,action FROM actions WHERE owner=? AND status='running'", (owner,)).fetchall()
            for row in ids:
                self._event(db, owner, "action.interrupted", {"execution_id": row["id"], "action": row["action"]})
            db.execute("UPDATE actions SET status='interrupted',ended=?,detail='restart' WHERE owner=? AND status='running'",
                       (self.clock(), owner))
            db.execute("UPDATE state SET activity='idle' WHERE owner=?", (owner,))
            return len(ids)

    def flush_experiences(self, owner):
        """Replay the durable outbox. The SENNMEM graph key is the stable receipt ID."""
        from services.core.plugin_manager import task_experience
        with self._db(owner) as db:
            rows = db.execute("SELECT behavior,receipt FROM experience WHERE owner=? AND delivered=0 LIMIT 4",
                              (owner,)).fetchall()
        if rows:
            graph = task_experience(self.path.parent / "experience", owner)
            for row in rows:
                graph.save(json.loads(row["receipt"]))
                with self._db(owner) as db:
                    db.execute("UPDATE experience SET delivered=1 WHERE owner=? AND behavior=?", (owner, row["behavior"]))
        return len(rows)

    def remember_screen_activity(self, owner, observation):
        """Serialize the saved preference and this short local graph commit with settings changes."""
        from services.core.plugin_manager import task_experience
        with self._db(owner) as db:
            settings = db.execute("SELECT settings FROM state WHERE owner=?", (owner,)).fetchone()[0]
            if not Settings.model_validate_json(settings).remember_screen_activity:
                return False
            graph = task_experience(self.path.parent / "experience", owner)
            return graph.remember_activity(observation)

    def recent_screen_activity(self, owner):
        from services.core.plugin_manager import task_experience
        return task_experience(self.path.parent / "experience", owner).recent_activity(self.clock())

    def screen_activity_on(self, owner, day):
        from services.core.plugin_manager import task_experience
        return task_experience(self.path.parent / "experience", owner).activity_on(day)

    def model_context(self, owner):
        """Goals are proposed intentions. Persisted verified evidence remains separately typed."""
        snapshot = self.snapshot(owner)
        with self._db(owner) as db:
            source = db.execute("SELECT goal_source FROM state WHERE owner=?", (owner,)).fetchone()[0]
            remembered = db.execute("""SELECT receipt FROM experience WHERE owner=? AND delivered=1
                                       ORDER BY rowid DESC LIMIT 4""", (owner,)).fetchall()
        goal = snapshot["current_goal"]
        shared_goal = None
        if goal and (source == "model_proposal" or goal in GOALS):
            shared_goal = {"intention": goal, "source": "model_proposal" if source == "model_proposal" else "local_rule"}
        plan = [{k: item[k] for k in ("action", "goal", "attention")} for item in snapshot["pending_intentions"][:3]]
        previous = snapshot["last_reflection"] or {}
        reflection = {"source": previous["source"]} if previous else None
        if reflection and previous["source"] == "desktop.renderer":
            reflection["status"] = "completed"
            if previous.get("action") in ACTIONS:
                reflection["action"] = previous["action"]
            if "attention" in previous:
                reflection["attention"] = previous["attention"]
        elif reflection:
            reflection["status"] = "verified_task_step"
        # These entries were confirmed by the renderer and successfully linked in SENNMEM.
        # Do not export free-form L2 memory, external contents or the owner's identity.
        memory = []
        for row in remembered:
            receipt = json.loads(row["receipt"])
            action = receipt["tool"].removeprefix("renderer.")
            attention = receipt["source"].removeprefix("desktop:")
            if action in ACTIONS and attention in ATTENTION:
                memory.append({"action": action, "attention": attention, "source": "renderer_receipt"})
        routine = snapshot.get("plan")
        daily = None if not routine else {"status":routine["status"], "next_action":routine["next_action"],
            "milestones":[{"action":s["action"],"status":s["status"]} for s in routine["milestones"]]}
        return {"current_goal": shared_goal, "daily_plan":daily, "prior_intentions": plan, "last_reflection": reflection,
                "confirmed_experience": memory}

    def record_task_outcome(self, owner, task_id, execution_id, receipt, notes):
        note = notes.by_execution(owner, task_id, execution_id)
        required = ("digest", "note_id", "tool", "observed_at")
        if (not note or note.get("verified") is not True or note.get("goal_met") is False or
                not all(isinstance(note.get(k), str) and note[k] for k in required) or
                note["digest"] != receipt.get("digest")):
            return False
        try:
            observed = datetime.fromisoformat(note["observed_at"]).timestamp()
        except (ValueError, OverflowError):
            return False
        fact = {k: note[k] for k in ("digest","note_id","tool","observed_at")}
        fact.update(source="orchestrator.verifier", task_id=task_id)
        with self._db(owner) as db:
            stored = db.execute("INSERT OR IGNORE INTO task_receipts VALUES(?,?,?)", (owner, execution_id, note["digest"]))
            if not stored.rowcount:
                return False
            previous = db.execute("SELECT reflection FROM state WHERE owner=?", (owner,)).fetchone()[0]
            previous_at = json.loads(previous).get("observed_at", 0) if previous else 0
            if isinstance(previous_at, str):
                previous_at = datetime.fromisoformat(previous_at).timestamp()
            if observed >= previous_at:
                fact["observed_at"] = observed
                db.execute("UPDATE state SET reflection=? WHERE owner=?", (_json(fact), owner))
            self._event(db, owner, "task.step_verified", fact)
        return True

    def sync_tasks(self, owner, notes):
        """Consume durable verifier receipts. Restart or concurrent delivery is idempotent."""
        with self._db(owner) as db:
            cursor = db.execute("SELECT seq FROM projection_cursor WHERE owner=?", (owner,)).fetchone()
        after = cursor[0] if cursor else 0
        batch = notes.receipts_after(owner, after)
        for row in batch:
            self.record_task_outcome(owner, row["task"], row["execution"], row, notes)
        if batch:
            with self._db(owner) as db:
                db.execute("""INSERT INTO projection_cursor VALUES(?,?) ON CONFLICT(owner)
                              DO UPDATE SET seq=max(seq,excluded.seq)""", (owner, batch[-1]["seq"]))
        return len(batch)

    def discard_screen_signal(self, owner):
        with self._db(owner) as db:
            db.execute("DELETE FROM signals WHERE owner=? AND kind='screen.changed'", (owner,))

    def decision_calls_today(self, owner):
        day = datetime.fromtimestamp(self.clock(), timezone.utc).date().isoformat()
        with self._db(owner) as db:
            row = db.execute("SELECT count FROM calls WHERE owner=? AND day=?", (owner, day)).fetchone()
        return row[0] if row else 0

    def offer(self, owner, kind, data):
        encoded = _json(data)
        if len(encoded.encode()) > 2048:
            raise ValueError("Cognition signal too large")
        with self._db(owner) as db:
            db.execute("""INSERT INTO signals VALUES(?,?,?,1,?,1) ON CONFLICT(owner,kind) DO UPDATE SET
                          at=excluded.at,count=min(count+1,255),data=excluded.data,revision=revision+1""",
                       (owner, _identifier(kind), self.clock(), encoded))
            db.execute("""DELETE FROM signals WHERE owner=? AND kind IN (SELECT kind FROM signals
                          WHERE owner=? ORDER BY at DESC,rowid DESC LIMIT -1 OFFSET 24)""", (owner,owner))

    def reserve(self, owner, daily, min_interval, *, lease_seconds=20, require_signals=True, signal_kind=None):
        """Charge all character inference against one lease and budget before provider I/O.

        The character's own wake schedule lives in MindStore. Those calls need no renderer
        signals and must leave queued renderer observations for their intended consumer.
        """
        now = self.clock()
        day = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
        with self._db(owner) as db:
            # Old social cues lose their context; task receipts remain durable in ResearchNotes.
            db.execute("DELETE FROM signals WHERE owner=? AND at<?", (owner, now - 3600))
            rows = []
            if require_signals:
                rows = db.execute("""SELECT * FROM signals WHERE owner=? AND (? IS NULL OR kind=?)
                                     ORDER BY at,kind""", (owner, signal_kind, signal_kind)).fetchall()
            if not daily or (require_signals and not rows):
                return None
            settings = db.execute("SELECT settings FROM state WHERE owner=?", (owner,)).fetchone()[0]
            policy = Settings.model_validate_json(settings)
            if not policy.enabled or policy.busy:
                return None
            if db.execute("SELECT 1 FROM calls WHERE owner=? AND lease_until>?", (owner,now)).fetchone():
                return None
            db.execute("""INSERT OR IGNORE INTO calls(owner,day,count,last,retry_at,failures)
                          VALUES(?,?,0,-1e20,-1e20,0)""", (owner,day))
            usage = db.execute("SELECT * FROM calls WHERE owner=? AND day=?", (owner,day)).fetchone()
            if usage["count"] >= min(daily, policy.daily_llm_budget) or now < max(usage["last"] + min_interval, usage["retry_at"]):
                return None
            token = str(uuid4())
            db.execute("UPDATE calls SET count=count+1,last=?,lease_until=?,token=? WHERE owner=? AND day=?",
                       (now, now + lease_seconds, token, owner, day))
            return day, [dict(row, data=json.loads(row["data"])) for row in rows], token

    def settle(self, owner, batch, *, success: bool | None, retry_delay, decision=None):
        """A caller that preempts inference passes None to release only its lease."""
        day, rows, token = batch
        with self._db(owner) as db:
            release = db.execute("UPDATE calls SET lease_until=0,token=NULL WHERE owner=? AND day=? AND token=?",
                                 (owner,day,token))
            if not release.rowcount:
                return False
            if success is None:
                return True
            if success:
                if decision is not None:
                    self._intend(db, owner, decision)
                    self._event(db, owner, "cognition.proposed", {"action":decision.action})
                for row in rows:
                    db.execute("DELETE FROM signals WHERE owner=? AND kind=? AND revision=?",
                               (owner, row["kind"], row["revision"]))
                    db.execute("""UPDATE signals SET count=max(1,count-?) WHERE owner=? AND kind=?
                                  AND revision>?""", (row["count"], owner, row["kind"], row["revision"]))
                db.execute("UPDATE calls SET failures=0,retry_at=0 WHERE owner=? AND day=?", (owner,day))
            else:
                failures = db.execute("SELECT failures FROM calls WHERE owner=? AND day=?", (owner,day)).fetchone()[0]
                backoff = min(3600, retry_delay * 2 ** min(failures,8))
                db.execute("UPDATE calls SET failures=failures+1,retry_at=? WHERE owner=? AND day=?",
                           (self.clock() + backoff, owner, day))
        return True
