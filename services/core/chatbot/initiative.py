"""Opt-in personal follow-ups and short-lived group conversational attention."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import time
from uuid import uuid4
from zoneinfo import ZoneInfo
from .checkin_preferences import TopicPreference, addresses, asks_for_space, blocking_topics, folded, topic_preferences
from .persona import get_persona_fallback_address


log = logging.getLogger(__name__)


from packages.protocol.contracts.delivery import waking_time_at


class GroupAttention:
    """One conversational handoff after a delivered directly addressed answer."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.focus = OrderedDict()

    def answered(self, room, speaker):
        self.focus[room] = (speaker, self.clock() + 120)
        self.focus.move_to_end(room)
        if len(self.focus) > 512:
            self.focus.popitem(last=False)

    def relinquish(self, room, speaker):
        if room in self.focus and self.focus[room][0] == speaker:
            self.focus.pop(room)

    def followup(self, room, speaker, text, *, consume=True):
        prior = self.focus.get(room)
        if not prior:
            return False
        owner, expiry = prior
        if self.clock() >= expiry:
            self.focus.pop(room, None)
            return False
        if owner != speaker:
            return False
        # After this user's first intervening turn the original invitation expires.
        if consume:
            self.focus.pop(room, None)
        if re.search(r"再[見见]|拜拜|晚安|已[經经]?解[決决]|[结結]束|換個話題|换个话题|\b(?:goodbye|bye|solved)\b", text, re.I):
            self.relinquish(room, speaker)
            return False
        continues = bool(len(text) <= 120 and re.search(
            r"^(?:然[後后]|接[著着]|[還还]有|[為为]什[麼么]|那[^。！？?!]{0,40}呢[？?。]?$|那(?:個|个|你|接|為|为|是|要|會|会)|"
            r"這(?:個|樣|句)|这(?:个|样|句)|你剛|你刚|能再|可以再|再[說说舉举]|what about\b|and then\b|why\b|can you elaborate\b)",
            text.strip(), re.I,
        ))
        if not continues:
            self.relinquish(room, speaker)
        return continues


@dataclass(frozen=True)
class PrivateRoom:
    bot_id: int
    user_id: int
    thread_id: int = 0

    @property
    def session(self):
        return f"telegram:{self.user_id}:{self.thread_id or 'root'}:{self.user_id}"

    @property
    def key(self):
        return f"{self.bot_id}:{self.user_id}:{self.thread_id}"


class Checkins:
    """Explicit appointments and one idle follow-up per opted-in conversation burst."""

    HELP = ("在私聊輸入 /checkin 30 話題，我會在 30 分鐘後來問一次。"
            "輸入 /checkin on 可開啟聊完後的主動關心，/checkin off 取消全部，/checkin status 查看狀態。")

    def __init__(self, path: Path, *, timezone: str = "Asia/Tokyo", clock=time.time, role_state_for=None,
                 dialog_backend=None, delivered_source_for=None):
        self.clock = clock
        self.role_state_for = role_state_for
        self.dialog_backend = dialog_backend
        self.delivered_source_for = delivered_source_for
        self.zone = ZoneInfo(timezone)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
        os.close(fd)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS checkin (
                room TEXT PRIMARY KEY, bot INTEGER NOT NULL, user INTEGER NOT NULL, thread INTEGER NOT NULL,
                auto INTEGER NOT NULL DEFAULT 0, auto_due REAL, appointment REAL, topic TEXT NOT NULL DEFAULT '',
                last_auto REAL, context TEXT NOT NULL DEFAULT '', version TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS checkin_auto ON checkin(bot,auto_due);
            CREATE INDEX IF NOT EXISTS checkin_appointment ON checkin(bot,appointment);
            CREATE TABLE IF NOT EXISTS checkin_command (
                room TEXT NOT NULL, event TEXT NOT NULL, reply TEXT NOT NULL, time REAL NOT NULL,
                PRIMARY KEY (room,event)
            );
            CREATE TABLE IF NOT EXISTS checkin_preference (
                room TEXT NOT NULL, topic TEXT NOT NULL, allowed INTEGER NOT NULL, statement TEXT NOT NULL,
                PRIMARY KEY (room,topic)
            );
            CREATE TABLE IF NOT EXISTS checkin_address (
                room TEXT NOT NULL, name TEXT NOT NULL, preferred INTEGER NOT NULL,
                PRIMARY KEY (room,name)
            );
            CREATE TABLE IF NOT EXISTS checkin_appointment_consent (room TEXT PRIMARY KEY, overridden TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS checkin_dialog_appointment (
                room TEXT PRIMARY KEY, source_id TEXT NOT NULL, store_id TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS checkin_dialog_input (
                room TEXT PRIMARY KEY, version TEXT NOT NULL, event TEXT NOT NULL
            );
        """)

    def close(self):
        self.db.close()

    def waking_time(self, epoch):
        return waking_time_at(epoch, self.zone)

    def _when(self, epoch):
        return datetime.fromtimestamp(epoch, self.zone).strftime("%m/%d %H:%M %Z")

    def command(self, room: PrivateRoom, args: list[str], *, event: str):
        now = self.clock()
        with self.db:
            prior = self.db.execute("SELECT reply FROM checkin_command WHERE room=? AND event=?",
                                    (room.key, event)).fetchone()
            if prior:
                # Legacy command receipts used a fixed salutation. Preserve the
                # original appointment time and idempotency on a retried update.
                return prior["reply"].replace("約好了，老師！", "約好了！", 1)
            if not args:
                return self.HELP
            mode = args[0].casefold()
            if mode == "status" and len(args) == 1:
                native = self._projected_appointment(room)
                if native and (self.dialog_backend is None or native["store_id"] != self.dialog_backend.storage_identity
                               or not self.dialog_backend.room_appointment(room, native["source_id"],
                                                                           datetime.fromtimestamp(now, self.zone))):
                    self.db.execute("UPDATE checkin SET appointment=NULL,topic='' WHERE room=?", (room.key,))
                row = self.db.execute("SELECT * FROM checkin WHERE room=?", (room.key,)).fetchone()
                state = "已開啟" if row and row["auto"] else "已關閉"
                appointment = self._when(row["appointment"]) if row and row["appointment"] else "目前沒有"
                return f"主動關心{state}。單次約定：{appointment}。"
            if mode == "off" and len(args) == 1:
                self._retire_projected(room)
                self.db.execute("DELETE FROM checkin WHERE room=?", (room.key,))
                self.db.execute("DELETE FROM checkin_appointment_consent WHERE room=?", (room.key,))
                self.db.execute("DELETE FROM checkin_dialog_appointment WHERE room=?", (room.key,))
                self.db.execute("DELETE FROM checkin_dialog_input WHERE room=?", (room.key,))
                reply = "已取消這段對話的主動關心和待送約定。"
            elif mode == "on" and len(args) == 1:
                self._ensure(room)
                self.db.execute("UPDATE checkin SET auto=1 WHERE room=?", (room.key,))
                reply = ("已開啟。之後我們聊完、安靜四小時，我最多每天主動問候一次。"
                         f"安靜時段是 22:00 到 08:00（{self.zone.key}）。")
            elif re.fullmatch(r"[0-9]{1,5}", mode) and 1 <= int(mode) <= 10080:
                topic = " ".join(args[1:])
                if len(topic) > 180:
                    return "請把想追問的話題縮短至 180 字以內。"
                due = self.waking_time(now + int(mode) * 60)
                self._ensure(room)
                self._set_appointment(room, topic, due)
                reply = f"約好了！我會在 {self._when(due)} 來問你一次。"
            else:
                return self.HELP
            self.db.execute("DELETE FROM checkin_command WHERE time<?", (now - 7*86400,))
            self.db.execute("INSERT INTO checkin_command VALUES (?,?,?,?)", (room.key, event, reply, now))
            return reply

    def _set_appointment(self, room, topic, due, *, source_id=None):
        existing_vetoes = blocking_topics(self._policy(room)[1], topic)
        self._retire_projected(room, replacing_with=source_id)
        self.db.execute("DELETE FROM checkin_dialog_input WHERE room=?", (room.key,))
        self.db.execute("INSERT OR REPLACE INTO checkin_appointment_consent VALUES (?,?)",
                        (room.key, json.dumps(sorted(existing_vetoes))))
        self.db.execute("DELETE FROM checkin_dialog_appointment WHERE room=?", (room.key,))
        if source_id is not None:
            self.db.execute("INSERT INTO checkin_dialog_appointment VALUES (?,?,?)",
                            (room.key, source_id, self.dialog_backend.storage_identity))
        self.db.execute("UPDATE checkin SET appointment=?,topic=?,auto_due=NULL,context='',version=? WHERE room=?",
                        (due, topic, uuid4().hex, room.key))

    def _projected_appointment(self, room):
        return self.db.execute("SELECT d.source_id,d.store_id,c.topic FROM checkin_dialog_appointment d "
            "JOIN checkin c ON c.room=d.room WHERE d.room=? AND c.appointment IS NOT NULL", (room.key,)).fetchone()

    def _retire_projected(self, room, replacing_with=None):
        prior = self._projected_appointment(room)
        if (prior and prior["source_id"] != replacing_with and self.dialog_backend is not None
                and prior["store_id"] == self.dialog_backend.storage_identity):
            self.dialog_backend.retire_room_appointment(room, prior["source_id"], prior["topic"],
                                                       datetime.fromtimestamp(self.clock(), self.zone))

    def _ensure(self, room):
        self.db.execute("INSERT OR IGNORE INTO checkin(room,bot,user,thread,version) VALUES (?,?,?,?,?)",
                        (room.key, room.bot_id, room.user_id, room.thread_id, uuid4().hex))

    def _remember_preferences(self, room, text):
        for name, preferred in addresses(text):
            if preferred:
                # A superseded nickname must not be reintroduced by a draft.
                self.db.execute("UPDATE checkin_address SET preferred=0 WHERE room=? AND preferred=1", (room.key,))
            self.db.execute("INSERT OR REPLACE INTO checkin_address VALUES (?,?,?)", (room.key, name, preferred))
        for rule in topic_preferences(text):
            if rule.topic == "*" and not rule.allowed:
                self.db.execute("DELETE FROM checkin_preference WHERE room=? AND allowed=1", (room.key,))
            self.db.execute("INSERT INTO checkin_preference VALUES (?,?,?,?) "
                            "ON CONFLICT(room,topic) DO UPDATE SET allowed=excluded.allowed,statement=excluded.statement",
                            (room.key, rule.topic, rule.allowed, rule.statement))
            # A newly withdrawn invitation also cancels an older explicit appointment
            # on that topic. A later /checkin N is fresh consent for that one occasion.
            row = self.db.execute("SELECT topic FROM checkin WHERE room=? AND appointment IS NOT NULL",
                                  (room.key,)).fetchone()
            if row and rule.blocks(row["topic"]):
                self.db.execute("UPDATE checkin SET appointment=NULL,topic='',version=? WHERE room=?",
                                (uuid4().hex, room.key))

    def _role_preferences(self, room):
        stance = self.role_state_for(room) if self.role_state_for else None
        original = (stance or {}).get("last_user_statement") or (stance or {}).get("last_real_exchange", {}).get("user", "")
        return stance, topic_preferences(original), dict(addresses(original))

    def _policy(self, room):
        stance, inherited, forms = self._role_preferences(room)
        rules = {rule.topic: rule for rule in inherited}
        if self.dialog_backend is not None:
            for row in self.dialog_backend.room_boundaries(room):
                key = folded(row["key"])
                rules[key] = TopicPreference(key, row["value"] == "allow", row["quote"])
        for row in self.db.execute("SELECT topic,allowed,statement FROM checkin_preference WHERE room=? ORDER BY topic",
                                   (room.key,)):
            rules[row["topic"]] = TopicPreference(row["topic"], bool(row["allowed"]), row["statement"])
        for row in self.db.execute("SELECT name,preferred FROM checkin_address WHERE room=? ORDER BY preferred,name",
                                   (room.key,)):
            forms[row["name"]] = bool(row["preferred"])
        preferred = next((name for name, wanted in reversed(list(forms.items())) if wanted), "")
        rejected = {name for name, wanted in forms.items() if not wanted}
        default = get_persona_fallback_address()
        if preferred and default and folded(preferred) != folded(default):
            rejected.add(default)
        return stance, tuple(rules.values()), preferred, sorted(rejected)

    def conversation_started(self, room: PrivateRoom, user_text: str = "", *, platform_event=None):
        # Cancel an armed idle question immediately, even while a draft is running.
        version = uuid4().hex
        with self.db:
            # Before a new turn can replace a legacy stance, retain its explicit
            # user-authored preferences. A newer instruction here wins on conflict.
            if self.role_state_for:
                try:
                    _, inherited, forms = self._role_preferences(room)
                except Exception as exc:
                    log.warning("Prior check-in preferences unavailable (%s)", type(exc).__name__)
                else:
                    self.db.executemany("INSERT OR IGNORE INTO checkin_preference VALUES (?,?,?,?)",
                        [(room.key, r.topic, r.allowed, r.statement) for r in inherited])
                    for name, preferred in forms.items():
                        if preferred and self.db.execute("SELECT 1 FROM checkin_address WHERE room=? AND preferred=1",
                                                         (room.key,)).fetchone():
                            continue
                        self.db.execute("INSERT OR IGNORE INTO checkin_address VALUES (?,?,?)", (room.key, name, preferred))
            self._remember_preferences(room, user_text)
            changed = self.db.execute("UPDATE checkin SET auto_due=NULL,context='',version=? WHERE room=? AND auto=1",
                                      (version, room.key)).rowcount
            self.db.execute("DELETE FROM checkin_dialog_input WHERE room=?", (room.key,))
            if changed and platform_event is not None and self.delivered_source_for is not None:
                self.db.execute("INSERT INTO checkin_dialog_input VALUES (?,?,?)", (room.key, version, platform_event))
        return version if changed else None

    def conversation_finished(self, room: PrivateRoom, user_text: str, assistant_text: str | None = None,
                              *, started_version: str | None = None, source_id: str | None = None):
        if not user_text.strip():
            return
        # Keep complete short exchanges only. A cut-off qualifier can reverse
        # whether the person wants a later follow-up.
        cue = (json.dumps({"user": user_text, "assistant": assistant_text}, ensure_ascii=False)
               if assistant_text is not None else user_text)
        now = self.clock()
        with self.db:
            row = self.db.execute("SELECT last_auto,version FROM checkin WHERE room=? AND auto=1", (room.key,)).fetchone()
            if row and (started_version is None or row["version"] == started_version):
                pending = self.db.execute("SELECT event FROM checkin_dialog_input WHERE room=?", (room.key,)).fetchone()
                if pending:
                    receipt = self.delivered_source_for(room, pending["event"])
                    if receipt is None or (receipt is not False and receipt != source_id):
                        # The delivery can be recovered after the memory commit succeeds.
                        return
                    self.db.execute("DELETE FROM checkin_dialog_input WHERE room=?", (room.key,))
                    if receipt is False:
                        return
                if source_id is not None and self.dialog_backend is not None:
                    appointment = self.dialog_backend.room_appointment(room, source_id, datetime.fromtimestamp(now, self.zone))
                    if appointment is not None:
                        due = datetime.fromisoformat(appointment["deliver_at"]).timestamp()
                        self._set_appointment(room, appointment["key"], due, source_id=source_id)
                        return
                # A user already named a time for this follow-up. Keep that time
                # even if another casual exchange would qualify for an idle draft.
                projected = self._projected_appointment(room)
                if projected:
                    if (self.dialog_backend is not None and projected["store_id"] == self.dialog_backend.storage_identity
                            and self.dialog_backend.room_appointment(room, projected["source_id"], datetime.fromtimestamp(now, self.zone))):
                        return
                    self.db.execute("UPDATE checkin SET appointment=NULL,topic='' WHERE room=?", (room.key,))
                # Direct callers may report only a completed exchange. Normal
                # delivery also captures revocations before asynchronous work.
                self._remember_preferences(room, user_text)
                if len(user_text) + len(assistant_text or "") > 1600:
                    return
                if source_id and self.dialog_backend is not None and self.dialog_backend.room_cancellation(room, source_id):
                    return
                if asks_for_space(user_text) or blocking_topics(self._policy(room)[1], user_text):
                    return
                earliest = now + 4*3600
                if row["last_auto"] is not None:
                    earliest = max(earliest, row["last_auto"] + 86400)
                due = self.waking_time(earliest)
                self.db.execute("UPDATE checkin SET auto_due=?,context=?,version=? WHERE room=? AND auto=1 AND version=?",
                                (due, cue, uuid4().hex, room.key, row["version"]))

    def _recover_appointments(self, bot_id, busy):
        if self.dialog_backend is None or self.delivered_source_for is None:
            return
        # The original bot event binds the confirmed delivery, scope and original
        # source ID. A later user turn or command has already replaced the version.
        rows = self.db.execute("SELECT c.user,c.thread,p.event FROM checkin_dialog_input p JOIN checkin c "
                               "ON c.room=p.room AND c.version=p.version WHERE c.bot=? AND c.auto=1", (bot_id,)).fetchall()
        now = datetime.fromtimestamp(self.clock(), self.zone)
        for row in rows:
            room = PrivateRoom(bot_id, row["user"], row["thread"])
            if busy(room):
                continue
            source_id = self.delivered_source_for(room, row["event"])
            if source_id is None:
                continue
            with self.db:
                if source_id:
                    item = self.dialog_backend.room_appointment(room, source_id, now)
                    if item is not None:
                        self._set_appointment(room, item["key"], datetime.fromisoformat(item["deliver_at"]).timestamp(),
                                              source_id=source_id)
                self.db.execute("DELETE FROM checkin_dialog_input WHERE room=?", (room.key,))

    async def dispatch_due(self, bot_id, *, can_send, busy, draft, send):
        self._recover_appointments(bot_id, busy)
        now = self.clock()
        if self.waking_time(now) != now:
            return
        rows = self.db.execute("""SELECT * FROM checkin WHERE bot=? AND (appointment<=? OR auto_due<=?)
                                  ORDER BY coalesce(appointment,auto_due),room LIMIT 100""",
                               (bot_id, now, now)).fetchall()
        for row in rows:
            room = PrivateRoom(row["bot"], row["user"], row["thread"])
            if busy(room):
                continue
            explicit = row["appointment"] is not None and row["appointment"] <= now
            due = row["appointment"] if explicit else row["auto_due"]
            version = uuid4().hex
            # Consume before any await, including inference and sending. An
            # ambiguous transport failure or crash must never send the item twice.
            sql = ("UPDATE checkin SET appointment=NULL,topic='',auto_due=NULL,context='',version=? "
                   if explicit else "UPDATE checkin SET auto_due=NULL,context='',version=? ")
            with self.db:
                claimed = self.db.execute(sql + "WHERE room=? AND version=?",
                                          (version, room.key, row["version"])).rowcount
            if not claimed or now - due > 2*3600 or not can_send(room):
                continue
            try:
                if explicit:
                    consent = self.db.execute("SELECT overridden FROM checkin_appointment_consent WHERE room=?",
                                              (room.key,)).fetchone()
                    overridden = set(json.loads(consent[0])) if consent else set()
                    if blocking_topics(self._policy(room)[1], row["topic"]) - overridden:
                        continue
                    text = (f"之前約好聊的「{row['topic']}」，現在進展怎麼樣？"
                            if row["topic"] else "到了我們約好的時間。現在想聊聊嗎？")
                else:
                    policy = self._policy(room)
                    stance, rules, preferred, rejected = policy
                    cue = row["context"]
                    if blocking_topics(rules, cue):
                        continue
                    if stance or rules or preferred or rejected:
                        try:
                            exchange = json.loads(cue)
                        except ValueError:
                            exchange = cue
                        cue = json.dumps({"latest_exchange": exchange, "private_role_state": stance,
                                          "preferred_address": preferred, "avoid_addresses": rejected,
                                          "explicit_contact_preferences": [rule.statement for rule in rules]},
                                         ensure_ascii=False)
                    if len(cue) > 12000:
                        continue
                    text = await draft(cue)
                    # Previously rejected forms can be substrings of the newly
                    # chosen name, e.g. "Sam" -> "Samantha".
                    remaining = folded(text or "")
                    if preferred:
                        remaining = remaining.replace(folded(preferred), "")
                    if (self._policy(room) != policy or blocking_topics(rules, text or "")
                            or any(folded(name) in remaining for name in rejected)):
                        continue
                if not text or not can_send(room) or busy(room):
                    continue
                now_send = self.clock()
                if self.waking_time(now_send) != now_send or now_send - due > 2*3600:
                    continue
                with self.db:
                    authorized = self.db.execute(
                        "UPDATE checkin SET version=?,last_auto=CASE WHEN ? THEN last_auto ELSE ? END "
                        "WHERE room=? AND version=?", (uuid4().hex, explicit, now_send, room.key, version),
                    ).rowcount
                if authorized:
                    if explicit:
                        native = self.db.execute("SELECT source_id,store_id FROM checkin_dialog_appointment WHERE room=?",
                                                 (room.key,)).fetchone()
                        if native and (self.dialog_backend is None or native["store_id"] != self.dialog_backend.storage_identity
                                or not self.dialog_backend.consume_room_appointment(room, native["source_id"],
                                    row["topic"], datetime.fromtimestamp(now_send, self.zone))):
                            continue
                    await send(room, text)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                log.warning("Personal check-in interrupted (%s)", type(error).__name__)
