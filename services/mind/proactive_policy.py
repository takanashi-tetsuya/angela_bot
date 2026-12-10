"""Two-stage proactive assistance policy: stage as a private note first, then gate outreach with strict restraint rules.

Background cognition never sends unsolicited help directly. Every proactive
candidate first settles in a private local notebook (``proactive-notes.sqlite``),
and is eligible for delivery only after passing opt-in, quiet-hours, foreground
priority, settling period, confidence, cooldown, deduplication, and daily cap
checks with crash-safe claim-before-send semantics.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from typing import Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

_TRIGGERS = frozenset({"due_task", "open_followup", "observed_blocker", "context_shift"})
_URGENCIES = frozenset({"low", "normal", "high"})
_URGENCY_RANK = {"high": 3, "normal": 2, "low": 1}
_UNSAFE_OUTREACH_RE = re.compile(r"https?://|```", re.I)


@dataclass(frozen=True, slots=True)
class ProactiveCandidate:
    """A potential proactive assistance thought produced during background cognition."""

    topic: str
    note: str
    trigger: Literal["due_task", "open_followup", "observed_blocker", "context_shift"]
    confidence: float
    offer_text: str = ""
    urgency: Literal["low", "normal", "high"] = "normal"
    source_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.topic, str) or not 1 <= len(self.topic.strip()) <= 120:
            raise ValueError("Proactive candidate topic must be 1..120 non-empty characters")
        if not isinstance(self.note, str) or not 1 <= len(self.note.strip()) <= 1000:
            raise ValueError("Proactive candidate private note must be 1..1000 characters")
        if self.trigger not in _TRIGGERS:
            raise ValueError(f"Unknown proactive trigger: {self.trigger!r}")
        if self.urgency not in _URGENCIES:
            raise ValueError(f"Unknown proactive urgency: {self.urgency!r}")
        if not isinstance(self.confidence, (int, float)) or not math.isfinite(self.confidence) or not (0.0 <= self.confidence <= 1.0):
            raise ValueError("Confidence must be a finite float in [0.0, 1.0]")
        if not isinstance(self.offer_text, str) or len(self.offer_text) > 240:
            raise ValueError("Optional offer_text must be at most 240 characters")


@dataclass(frozen=True, slots=True)
class ProactiveRestraintPolicy:
    """Restraint thresholds preventing unsolicited interruptions."""

    min_settle_seconds: float = 300.0
    min_confidence: float = 0.75
    min_outreach_interval_seconds: float = 4 * 3600.0
    max_daily_outreach: int = 2
    dedup_window_seconds: float = 24 * 3600.0
    note_ttl_seconds: float = 48 * 3600.0
    timezone_name: str = "Asia/Tokyo"


@dataclass(frozen=True, slots=True)
class DeliveryContext:
    """Current live state checked before promoting a private note to outreach."""

    enabled: bool
    silent: bool
    busy: bool
    foreground_active: bool
    quiet_enabled: bool = True
    quiet_start: int = 1320
    quiet_end: int = 480
    user_asked_for_space: bool = False
    blocked_topics: frozenset[str] = frozenset()


def is_quiet_hours(now: float, *, quiet_start: int, quiet_end: int, timezone_name: str = "Asia/Tokyo") -> bool:
    """Return True when local wall-clock time falls inside [quiet_start, quiet_end) minutes."""
    local = datetime.fromtimestamp(now, ZoneInfo(timezone_name))
    minute = local.hour * 60 + local.minute
    if quiet_start == quiet_end:
        return False
    if quiet_start < quiet_end:
        return quiet_start <= minute < quiet_end
    # Wrap-around overnight window (e.g., 22:00..08:00 -> 1320..480).
    return minute >= quiet_start or minute < quiet_end


def _local_day_start(now: float, timezone_name: str) -> float:
    tz = ZoneInfo(timezone_name)
    local = datetime.fromtimestamp(now, tz)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return start.timestamp()


def _normalize_topic(topic: str) -> str:
    return " ".join(topic.strip().casefold().split())


def _safe_offer_text(text: str) -> bool:
    clean = text.strip()
    return bool(clean) and len(clean) <= 240 and not _UNSAFE_OUTREACH_RE.search(clean)


class ProactiveNotebook:
    """Private SQLite notebook storing staged proactive notes and durable outreach decisions."""

    def __init__(self, path: str | Path, *, clock=time.time) -> None:
        self.path = Path(path)
        self.clock = clock
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = self.path.parent.lstat()
        if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid() or directory.st_mode & 0o022:
            raise PermissionError("Proactive notebook requires an operator-owned directory")
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_nlink != 1 or info.st_mode & 0o077):
                raise PermissionError("Proactive notebook must be a private regular file")
        finally:
            os.close(fd)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """CREATE TABLE IF NOT EXISTS proactive_notes (
                    id TEXT PRIMARY KEY,
                    topic_key TEXT NOT NULL,
                    topic TEXT NOT NULL,
                    digest TEXT NOT NULL,
                    note TEXT NOT NULL,
                    offer_text TEXT NOT NULL DEFAULT '',
                    trigger TEXT NOT NULL,
                    urgency TEXT NOT NULL,
                    confidence REAL NOT NULL,
                    source_ids TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL CHECK(status IN ('staged','reserved','delivered','suppressed','uncertain','expired')),
                    staged_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    outreach_at REAL,
                    reaffirmed_count INTEGER NOT NULL DEFAULT 1,
                    reason TEXT NOT NULL DEFAULT ''
                )"""
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS proactive_notes_status ON proactive_notes(status, staged_at)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS proactive_notes_topic ON proactive_notes(topic_key, outreach_at)"
            )

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def stage_private_note(
        self,
        candidate: ProactiveCandidate,
        *,
        policy: ProactiveRestraintPolicy | None = None,
    ) -> dict[str, object]:
        """Stage a proactive candidate strictly as a private note (never delivers immediately)."""
        pol = policy if policy is not None else ProactiveRestraintPolicy()
        now = self.clock()
        topic_clean = candidate.topic.strip()
        topic_key = _normalize_topic(topic_clean)
        note_clean = candidate.note.strip()
        offer_clean = candidate.offer_text.strip()
        digest = sha256(f"{topic_key}\n{note_clean}".encode("utf-8")).hexdigest()

        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                """SELECT * FROM proactive_notes
                   WHERE topic_key=? AND digest=? AND status='staged' AND expires_at>?
                   LIMIT 1""",
                (topic_key, digest, now),
            ).fetchone()
            if existing is not None:
                new_conf = max(float(existing["confidence"]), float(candidate.confidence))
                new_offer = offer_clean or str(existing["offer_text"])
                db.execute(
                    """UPDATE proactive_notes
                       SET confidence=?, offer_text=?, updated_at=?, reaffirmed_count=reaffirmed_count+1
                       WHERE id=?""",
                    (new_conf, new_offer, now, existing["id"]),
                )
                row = db.execute("SELECT * FROM proactive_notes WHERE id=?", (existing["id"],)).fetchone()
                return dict(row)

            note_id = "pnote-" + uuid4().hex
            db.execute(
                """INSERT INTO proactive_notes(
                       id, topic_key, topic, digest, note, offer_text, trigger, urgency,
                       confidence, source_ids, status, staged_at, updated_at, expires_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,'staged',?,?,?)""",
                (
                    note_id,
                    topic_key,
                    topic_clean,
                    digest,
                    note_clean,
                    offer_clean,
                    candidate.trigger,
                    candidate.urgency,
                    float(candidate.confidence),
                    json.dumps(list(candidate.source_ids), ensure_ascii=False),
                    now,
                    now,
                    now + pol.note_ttl_seconds,
                ),
            )
            row = db.execute("SELECT * FROM proactive_notes WHERE id=?", (note_id,)).fetchone()
            return dict(row)

    def list_private_notes(self, *, status: str | None = None) -> list[dict[str, object]]:
        with self._db() as db:
            if status is None:
                rows = db.execute("SELECT * FROM proactive_notes ORDER BY staged_at DESC, id").fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM proactive_notes WHERE status=? ORDER BY staged_at DESC, id",
                    (status,),
                ).fetchall()
            return [dict(r) for r in rows]

    def suppress(self, note_id: str, *, reason: str = "suppressed") -> bool:
        with self._db() as db:
            return (
                db.execute(
                    """UPDATE proactive_notes SET status='suppressed', reason=?, updated_at=?
                       WHERE id=? AND status IN ('staged','reserved')""",
                    (reason, self.clock(), note_id),
                ).rowcount
                == 1
            )

    def claim_for_delivery(
        self,
        ctx: DeliveryContext,
        *,
        policy: ProactiveRestraintPolicy | None = None,
    ) -> tuple[dict[str, object] | None, str]:
        """Evaluate all restraint rules and atomically reserve at most one settled private note."""
        pol = policy if policy is not None else ProactiveRestraintPolicy()
        now = self.clock()

        if not ctx.enabled:
            return None, "disabled"
        if ctx.silent:
            return None, "silent"
        if ctx.busy:
            return None, "busy"
        if ctx.foreground_active:
            return None, "foreground_active"
        if ctx.user_asked_for_space:
            return None, "user_asked_for_space"
        if ctx.quiet_enabled and is_quiet_hours(
            now,
            quiet_start=ctx.quiet_start,
            quiet_end=ctx.quiet_end,
            timezone_name=pol.timezone_name,
        ):
            return None, "quiet_hours"

        blocked_keys = {_normalize_topic(t) for t in ctx.blocked_topics}
        day_start = _local_day_start(now, pol.timezone_name)

        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "UPDATE proactive_notes SET status='expired', updated_at=? WHERE status='staged' AND expires_at<=?",
                (now, now),
            )

            today_count = db.execute(
                """SELECT COUNT(*) FROM proactive_notes
                   WHERE status IN ('reserved','delivered','uncertain') AND outreach_at>=?""",
                (day_start,),
            ).fetchone()[0]
            if today_count >= pol.max_daily_outreach:
                return None, "daily_cap"

            last_outreach = db.execute(
                """SELECT MAX(outreach_at) FROM proactive_notes
                   WHERE status IN ('reserved','delivered','uncertain')"""
            ).fetchone()[0]
            if last_outreach is not None and now - float(last_outreach) < pol.min_outreach_interval_seconds:
                return None, "cooldown"

            staged_rows = db.execute(
                "SELECT * FROM proactive_notes WHERE status='staged' AND expires_at>? ORDER BY staged_at ASC",
                (now,),
            ).fetchall()
            if not staged_rows:
                return None, "no_candidates"

            eligible: list[sqlite3.Row] = []
            saw_unsettled = False
            saw_low_confidence = False
            saw_recent_dup = False
            for row in staged_rows:
                if row["topic_key"] in blocked_keys:
                    continue
                if not _safe_offer_text(str(row["offer_text"])):
                    continue
                if float(row["confidence"]) < pol.min_confidence:
                    saw_low_confidence = True
                    continue
                if now - float(row["staged_at"]) < pol.min_settle_seconds:
                    saw_unsettled = True
                    continue
                recent_same_topic = db.execute(
                    """SELECT 1 FROM proactive_notes
                       WHERE topic_key=? AND status IN ('reserved','delivered','uncertain')
                         AND outreach_at>? LIMIT 1""",
                    (row["topic_key"], now - pol.dedup_window_seconds),
                ).fetchone()
                if recent_same_topic is not None:
                    saw_recent_dup = True
                    continue
                eligible.append(row)

            if not eligible:
                if saw_unsettled:
                    return None, "settling_in_private_note"
                if saw_recent_dup:
                    return None, "topic_deduplicated"
                if saw_low_confidence:
                    return None, "below_confidence_threshold"
                return None, "no_eligible_offer"

            eligible.sort(
                key=lambda r: (
                    -_URGENCY_RANK.get(str(r["urgency"]), 0),
                    -float(r["confidence"]),
                    float(r["staged_at"]),
                )
            )
            chosen = eligible[0]
            db.execute(
                "UPDATE proactive_notes SET status='reserved', outreach_at=?, updated_at=? WHERE id=? AND status='staged'",
                (now, now, chosen["id"]),
            )
            reserved = db.execute("SELECT * FROM proactive_notes WHERE id=?", (chosen["id"],)).fetchone()
            return dict(reserved), "reserved"

    def finish_delivery(self, note_id: str, outcome: Literal["delivered", "suppressed", "uncertain"], *, reason: str = "") -> bool:
        if outcome not in {"delivered", "suppressed", "uncertain"}:
            raise ValueError(f"Invalid delivery outcome: {outcome!r}")
        with self._db() as db:
            return (
                db.execute(
                    """UPDATE proactive_notes SET status=?, reason=?, updated_at=?
                       WHERE id=? AND status='reserved'""",
                    (outcome, reason, self.clock(), note_id),
                ).rowcount
                == 1
            )
