"""Audience-bound dialog memory with source revisions and native associative graph retrieval."""
from __future__ import annotations

import asyncio
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import datetime, time, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from zoneinfo import ZoneInfo
from threading import Lock

from packages.protocol.contracts.memory import RetrievedMemory, is_personal_viewing_recall
from packages.protocol.contracts.identity import PlatformIdentity
from .dialog_continuity import previous_exchange


_JA_PERSONAL_ADDRESS = r"(?:私|僕)(?:の(?:呼び名|名前|ニックネーム)|(?:を|のこと[はを])何と呼)"
_ADDRESS_QUERY = re.compile(r"稱呼|称呼|怎[麼么](?:叫|喊)|叫我|喊我|名字|\b(?:address|name|nickname|call(?:ed)? me)\b|" + _JA_PERSONAL_ADDRESS, re.I)
_HISTORICAL = re.compile(r"之[前後后]|以前|過去|过去|當初|当初|原本|最早|最初|當時|当时|曾經|曾经|以前は|昔は|昔の|当時|過去の|かつて|\b(?:before|previous(?:ly)?|used to|then|original(?:ly)?|at the time)\b", re.I)
_INTEREST_QUERY = re.compile(r"(?:我的?|我有什[麼么])(?:[興兴]趣|[愛爱]好)|我(?:平[時时])?喜[歡欢](?:什[麼么]|哪些)"
                             r"|\bmy (?:hobbies|interests)\b|\bwhat (?:do|did) I (?:like|love)\b", re.I)
_STATE_QUERY = re.compile(r"截至|截止到|怎[麼么](?:[稱称]呼|叫|喊)我|我的(?:[稱称]呼|名字)"
                          r"|\bas of\b|\bmy (?:name|nickname)\b|\bcall(?:ed)? me\b|" + _JA_PERSONAL_ADDRESS, re.I)


class DialogBackend:
    previous_exchange = staticmethod(previous_exchange)
    backend_name = "sennmem-dialog"

    def __init__(self, directory, timezone="Asia/Tokyo", *, command=None):
        self.path = Path(directory).absolute() / "dialog.sqlite"
        self.zone = ZoneInfo(timezone)
        self.checkin_zone = ZoneInfo(os.getenv("AEVNEMA_CHECKIN_TIMEZONE", "Asia/Tokyo"))
        self.storage_identity = ""
        self.command = command
        self.personal_owner = None
        self._recall_access = {}
        self._recall_access_lock = Lock()

    @classmethod
    def from_env(cls, root, **options):
        return cls(Path(root) / os.getenv("AEVNEMA_DIALOG_DIR", "data/sennmem-dialog"),
                   os.getenv("AEVNEMA_DIALOG_TIMEZONE", os.getenv("AEVNEMA_CHECKIN_TIMEZONE", "Asia/Tokyo")),
                   command=os.getenv("SENNMEM_EXPLORATION_COMMAND"),
                   **options)

    def recorded_at(self):
        return datetime.now(self.zone).isoformat()

    async def initialize(self):
        from .src.sennmem.dialog_graph import dialog_controller, dialog_graph_sources, recall_dialog_events

        self._controller = dialog_controller(self.command)
        self._graph_sources, self._rank = dialog_graph_sources, recall_dialog_events
        self.initialize_source_ledger()

    def initialize_source_ledger(self):
        try:
            from packages.plugins.memory.src.sennmem.dialog_memory import DialogMemory
            from packages.plugins.memory.src.sennmem.dialog_encoding import encode_turn
            from packages.plugins.memory.src.sennmem.episode_time import calendar_window
            from packages.plugins.memory.src.sennmem.implicit_preference import implicit_query
        except ImportError as exc:
            raise RuntimeError("Install the SENNMEM package with dialog memory support in the chatbot environment") from exc
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._open, self._encode = DialogMemory, encode_turn
        self._calendar = calendar_window
        self._method_query = implicit_query
        with closing(self._open(self.path, "metadata")) as store:
            self.storage_identity = store.storage_identity

    async def close(self):
        await asyncio.to_thread(self._flush_recall_access)
        self.storage_identity = ""

    def _flush_recall_access(self):
        # Normal recall updates RAM only. Persist at orderly Core shutdown.
        with self._recall_access_lock:
            snapshot = {scope: dict(times) for scope, times in self._recall_access.items()}
        # Do not hold this lock while waiting on SQLite: a concurrent read
        # snapshot may still be finishing its in-memory annotation.
        for scope, times in snapshot.items():
            with closing(self._open(self.path, scope)) as store:
                if store.storage_identity != self.storage_identity:
                    raise RuntimeError("The active dialog store has been replaced")
                store.flush_recall_times(times)
            with self._recall_access_lock:
                pending = self._recall_access.get(scope, {})
                for source, when in times.items():
                    if pending.get(source) == when:
                        pending.pop(source)
                if not pending:
                    self._recall_access.pop(scope, None)

    def _annotate_recall_times(self, store, raw, observed_at):
        records = [(item["id"], item) for item in raw["events"]]
        records.extend((item["source_id"], item) for key in ("claims", "history")
                       for item in raw.get(key, ()) if item.get("source_id"))
        records.extend((item["reply_id"], item) for item in raw.get("clarifications", ()))
        if not records:
            return
        stored = store.recall_times(source for source, _ in records)
        now = observed_at.astimezone(timezone.utc).isoformat(timespec="microseconds")
        with self._recall_access_lock:
            pending = self._recall_access.setdefault(store.scope, {})
            previous_times = {source: max(stored.get(source, ""), pending.get(source, ""))
                              for source, _ in records}
            for source, item in records:
                previous = previous_times[source]
                item["previous_recalled_at"] = previous or None
                item["recalled_at"] = now
                pending[source] = max(previous, now)

    def _personal_scope(self, identity, session_id):
        return self.personal_owner.memory_scope(identity, session_id) if self.personal_owner else (identity, session_id)

    def _speaker(self, identity, session_id):
        return self._personal_scope(identity, session_id)[0].platform_user_id

    @contextmanager
    def _store(self, identity, session_id):
        if not self.storage_identity:
            raise RuntimeError("Dialog backend is not initialized")
        if not isinstance(identity, PlatformIdentity):
            raise ValueError("A verified platform identity is required")
        identity, session_id = self._personal_scope(identity, session_id)
        # Only the local terminal's user identity is known to be private across
        # arbitrary session labels. Adapter-provided room/topic IDs remain bound.
        audience = identity.key if identity.platform == "console" else (session_id or identity.key)
        payload = json.dumps([identity.platform, identity.platform_user_id, audience], ensure_ascii=False)
        scope = sha256(payload.encode("utf-8")).hexdigest()
        with closing(self._open(self.path, scope)) as store:
            if store.storage_identity != self.storage_identity:
                raise RuntimeError("The active dialog store has been replaced")
            yield store

    def candidate_sources(self, scope, question, reports, raw):
        reports, scores, raw["graph"] = self._graph_sources(question, reports, controller=self._controller)
        return reports, scores

    def authorize_knowledge_bases(self, identity, knowledge_bases):
        if knowledge_bases:
            raise ValueError("This conversation backend has no document libraries")
        return ()

    async def commit_delivered_exchange(self, identity, user_text, reply_text, *, delivery_id, session_id,
                                        recorded_at, clarification_of=None):
        from packages.protocol.contracts.delivery import exchange_turn_id
        from .dialog_continuity import asked_for_details
        # The delivery receipt supplies only original human text. Assistant
        # assertions, generated vision captions and transport notices cannot
        # become user facts. The ordinary journal retains the two-sided exchange.
        event, claims = self._encode(source_id=exchange_turn_id(delivery_id, "user"), speaker=self._speaker(identity, session_id),
                                     role="user", recorded_at=recorded_at, text=user_text)
        if (identity.platform == "telegram" and identity.platform_user_id.isdigit() and
                re.fullmatch(rf"telegram:{identity.platform_user_id}:(?:root|[0-9]+):{identity.platform_user_id}", session_id)):
            from packages.protocol.contracts.delivery import waking_time_at
            def schedule(claim):
                if claim.kind != "appointment":
                    return claim
                requested = datetime.fromisoformat(claim.due_at)
                start = waking_time_at(requested.timestamp(), self.checkin_zone)
                return replace(claim, deliver_at=datetime.fromtimestamp(start, self.checkin_zone).isoformat())
            claims = tuple(schedule(claim) for claim in claims)
        with self._store(identity, session_id) as store:
            # Console sessions share one private memory scope, but a source from
            # one live conversation cannot be used as a predecessor in another.
            def prompt_locator(turn_id):
                return sha256(json.dumps([self._personal_scope(identity, session_id)[1], turn_id], ensure_ascii=False).encode()).hexdigest()
            prompt_id = (prompt_locator(exchange_turn_id(delivery_id, "assistant"))
                         if asked_for_details(reply_text) else None)
            prior = None
            if clarification_of is not None:
                if (not isinstance(clarification_of, (tuple, list)) or len(clarification_of) != 2
                        or not all(isinstance(item, str) and item for item in clarification_of)):
                    raise ValueError("invalid previous dialog exchange")
                prior = (clarification_of[0], prompt_locator(clarification_of[1]))
            store.write(event, claims, clarification_of=prior, clarifying_prompt_id=prompt_id, bind_interest_denials=True)

    async def recall(self, identity, question, route=None, *, session_id=None, original_question=None,
                     allowed_scopes=None, knowledge_bases=None, **kwargs):
        self.authorize_knowledge_bases(identity, knowledge_bases)
        raw = {"backend": self.backend_name, "events": [], "claims": [], "memories": [], "knowledge": []}
        if allowed_scopes is not None:
            return RetrievedMemory("", raw, error="Dialog backend does not accept graph source-scope identifiers")
        if route is not None and not route.user:
            return RetrievedMemory("", raw)
        return await asyncio.to_thread(self._recall, identity, session_id, original_question or question, raw)

    def _recall(self, identity, session_id, question, raw):
        from .dialog_calendar import month_events, query_window
        from .dialog_preferences import CallerPreferences, caller_interest_query
        observed_at = datetime.fromisoformat(self.recorded_at()).astimezone(self.zone)
        reference_date = observed_at.date()
        window, expanded = query_window(question, reference_date, self._calendar)
        if window.basis == "ambiguous":
            return RetrievedMemory("", raw)
        cutoff = datetime.combine(datetime.fromisoformat(window.end).date(), time.max, self.zone) if window.end else None
        viewing = is_personal_viewing_recall(question)
        owner_state, interest_topic = caller_interest_query(question)
        method = None
        if (window.basis == "unrestricted" and not owner_state
                and not _HISTORICAL.search(question) and not _ADDRESS_QUERY.search(question)):
            method = self._method_query(question, ("I", "我"))
        general_interest = owner_state or bool(_INTEREST_QUERY.search(question))
        state_at_date = (cutoff is not None and window.basis not in {"utterance", "recent_report"}
                         and (window.basis == "state" or general_interest or bool(_STATE_QUERY.search(question))))
        if state_at_date:
            window = replace(window, basis="state")
        dated_originals_only = cutoff is not None and not state_at_date
        claim_cutoff = observed_at if owner_state and not cutoff else cutoff
        with self._store(identity, session_id) as store, store.read_snapshot():
            # For a state snapshot, both the claim and its source had to be known
            # by the cutoff. An occurrence question can use later eyewitness reports.
            reports = [replace(event, recorded_at=datetime.fromisoformat(event.recorded_at).astimezone(self.zone).isoformat())
                       for event in store.events()
                       if event.role == "user" and event.speaker == self._speaker(identity, session_id)
                       and (not (state_at_date or owner_state) or datetime.fromisoformat(event.recorded_at) <= claim_cutoff)]
            if viewing:
                from .src.sennmem.dialog_viewing import as_viewing_report
                reports = [matched for report in reports if (matched := as_viewing_report(report, window))]
            reports, source_scores = self.candidate_sources(store.scope, question, reports, raw)
            if not reports:
                return RetrievedMemory("", raw)
            source_ids = {report.source_id for report in reports}
            if method is not None:
                from .dialog_methods import recall_methods
                return recall_methods(store, method, speaker=self._speaker(identity, session_id),
                                      until=observed_at, zone=self.zone, raw=raw, source_ids=source_ids)
            evidence = CallerPreferences(reports, interest_topic)
            calendar_details = {}
            if viewing:
                # Eligible L2 sources already match the person, action and civil date.
                # A second lexical-overlap gate would discard Japanese originals for Chinese questions.
                events = sorted(reports, key=lambda event: (event.event_on or "", event.recorded_at), reverse=True)[:8]
            elif window.precision == "month":
                raw["calendar_window"] = {"basis": window.basis, "start": window.start, "end": window.end}
                events, calendar_details = month_events(expanded, window, reports, reference_date)
            else:
                events = self._rank(expanded, reports, reference_date=reference_date, limit=8,
                                    source_scores=source_scores)
            hits = {event.source_id for event in events}
            preferences = [] if dated_originals_only else store.claims_for_sources(hits, kind="preference")
            history_keys = {r["key"] for r in preferences if evidence.supports(r)
                            and (not owner_state or r["key"].startswith("interest:"))}
            historic = bool(_HISTORICAL.search(question) or cutoff)
            active_interests = {}
            if owner_state and not historic:
                for kind in ("preference", "hypothesis"):
                    rows = store.current_claims(kind, claim_cutoff)
                    active_interests[kind] = [
                        r for r in rows if r["key"].startswith("interest:") and evidence.supports(r, current=True)
                        and (kind != "hypothesis" or (not interest_topic and r["support_count"] >= 2
                             and store.habitual_source_current(r["source_id"], r["value"], claim_cutoff)))]
                ids = {row["source_id"] for rows in active_interests.values() for row in rows}
                ids.update(evidence.habitual_sources(store, claim_cutoff))
                # A current interest needs an effective claim or the caller's
                # explicit habitual report, including on records without a typed claim.
                ranked = [event for event in events if event.source_id in ids]
                missing = ids.difference(event.source_id for event in ranked)
                ranked.extend(event for event in reversed(reports) if event.source_id in missing)
                events = ranked[:8]
            if _ADDRESS_QUERY.search(question) and not historic:
                address = store.current("preference", "address")
                if address is not None and address["source_id"] not in source_ids:
                    address = None
                if address or any(row["source_id"] in source_ids for row in store.history("preference", "address")):
                    raw["current_address"] = ({"status": "active", "value": address["value"],
                                               "source_id": address["source_id"]} if address else {"status": "unknown"})
                earlier_names = {claim["source_id"] for claim in preferences if claim["key"] == "address"
                                 and (not address or claim["source_id"] != address["source_id"])}
                events = [event for event in events if event.source_id not in earlier_names]
            for event in events:
                item = {"id": event.source_id, "speaker": event.speaker, "recorded_at": event.recorded_at,
                        "event_on": event.event_on, "original": event.text}
                if event.source_id in calendar_details:
                    item["calendar_evidence"] = calendar_details[event.source_id]
                if len(json.dumps(raw["events"] + [item], ensure_ascii=False)) > 8000:
                    continue
                raw["events"].append(item)
                raw["memories"].append({"id": event.source_id, "memory": event.text})
            # Date-constrained recall and verified preferences already supply their
            # own evidence contracts. Supplement only ordinary episode requests.
            if not cutoff and not general_interest and not _ADDRESS_QUERY.search(question):
                visible = [e["id"] for e in raw["events"]]
                details = []
                for followup in store.clarifications(visible):
                    if followup["source_id"] not in source_ids:
                        continue
                    item = {"anchor_id": followup["anchor_source_id"], "reply_id": followup["source_id"],
                            "speaker": followup["speaker"], "recorded_at": followup["recorded_at"]}
                    if item["reply_id"] not in visible:
                        item["original"] = followup["text"]
                    if len(json.dumps(raw["events"] + details + [item], ensure_ascii=False)) <= 8000:
                        details.append(item)
                    if len(details) >= 2:
                        break
                if details:
                    raw["clarifications"] = details
            claim_kinds = (() if dated_originals_only else ("preference", "hypothesis") if owner_state
                           else ("preference", "boundary", "appointment", "hypothesis"))
            for kind in claim_kinds:
                if kind in active_interests:
                    current = active_interests[kind]
                elif general_interest and kind in {"preference", "hypothesis"}:
                    current = store.current_claims(kind, claim_cutoff)
                else:
                    current = store.current_claims(kind, claim_cutoff, source_ids=hits, include_keys=("address",))
                for claim in current:
                    if claim["source_id"] not in source_ids or any(
                            source not in source_ids for source in claim.get("support_ids", ())):
                        continue
                    if kind not in active_interests and not evidence.supports(claim, current=True):
                        continue
                    if kind == "hypothesis" and claim["support_count"] < 2:
                        continue
                    item = {k: claim[k] for k in ("kind", "key", "value", "quote", "source_id", "recorded_at")}
                    if kind == "appointment":
                        item["due_at"] = claim["due_at"]
                        item["deliver_at"] = claim["deliver_at"]
                    if kind == "hypothesis":
                        item["support_ids"] = claim["support_ids"]
                    if len(json.dumps(raw["claims"] + [item], ensure_ascii=False)) <= 3000:
                        raw["claims"].append(item)
                    if kind == "preference" and general_interest and claim["key"].startswith("interest:"):
                        history_keys.add(claim["key"])
            for key in sorted(history_keys):
                if store.current("preference", key, claim_cutoff) is None:
                    withdrawals = [row for row in store.history("retract", key, claim_cutoff)
                                   if row["source_id"] in source_ids]
                    item = {"kind": "inactive_preference", "key": key}
                    if withdrawals:
                        item.update({k: withdrawals[-1][k] for k in ("source_id", "quote", "recorded_at")})
                    if len(json.dumps(raw["claims"] + [item], ensure_ascii=False)) <= 3000:
                        raw["claims"].append(item)
            # For an ordinary present-state lookup, a retrieved old revision
            # must also expose its relevant successor/withdrawal. Do not infer
            # that an unrelated newer episode supersedes an older fact.
            if not dated_originals_only:
                related = store.claims_for_sources(hits)
                history_keys.update(r["key"] for r in related
                                    if r["kind"] in {"preference", "retract"} and evidence.supports(r)
                                    and (not owner_state or r["key"].startswith("interest:")))
            if (historic or history_keys) and not dated_originals_only:
                if _ADDRESS_QUERY.search(question):
                    history_keys.add("address")
                raw["history"] = []
                for key in sorted(history_keys):
                    rows = sorted((r for r in store.history("preference", key, cutoff) + store.history("retract", key, cutoff)
                                   if r["source_id"] in source_ids and evidence.supports(r)), key=lambda c: (c["recorded_at"], c["seq"]))
                    # Keep adjacent revision boundaries before truncating the
                    # display. These are observation times, not assumed real-world dates.
                    next_revision = {r["seq"]: rows[i + 1]["recorded_at"] if i + 1 < len(rows) else None
                                     for i, r in enumerate(rows)}
                    if len(rows) > 4:
                        rows = rows[:1] + rows[-3:]
                    effective = store.current("preference", key, cutoff)
                    for claim in rows:
                        item = {k: claim[k] for k in ("kind", "key", "value", "quote", "recorded_at", "source_id")}
                        item["known_from"] = claim["recorded_at"]
                        item["next_report_at"] = next_revision[claim["seq"]]
                        item["effective_at_cutoff"] = bool(effective and effective["source_id"] == claim["source_id"]
                                                          and claim["kind"] == "preference"
                                                          and evidence.supports(claim, current=True))
                        if len(json.dumps(raw["history"] + [item], ensure_ascii=False)) <= 3000:
                            raw["history"].append(item)
                raw["history_as_of"] = cutoff.isoformat() if cutoff else "current"
            self._annotate_recall_times(store, raw, observed_at)
            raw["temporal_reference"] = {
                "as_of": (cutoff or observed_at).isoformat(),
                "observed_at": observed_at.isoformat(),
                "timezone": str(self.zone),
            }
        if not any(raw.get(key) for key in ("events", "claims", "history", "current_address")):
            return RetrievedMemory("", raw)
        caller_name = ""
        if re.search(_JA_PERSONAL_ADDRESS, question) and raw.get("current_address", {}).get("status") == "active":
            label = raw["current_address"]["value"]
            caller_name = f"The user directly specified their current form of address as {label!r}. Use it for this conversation partner.\n"
        context = ("MEMORY FOR THIS CONVERSATION AUDIENCE. events contain the user's original words, which may include quotations, hypotheses, corrections, or questions. Report dates and event dates are separate. "
                   "claims list statements directly supported by original text; for a specified date, use the version valid at history_as_of. hypothesis means unconfirmed speculation. "
                   "Use the user's latest report for their preferences; the character may have her own tastes and judgment. "
                   "When current_address.status is unknown, prior forms of address are no longer supported; if none is specified in this turn, omit the address or ask. "
                   "history lists earlier settings and withdrawals of forms of address or preferences; for the past, use the version effective then. "
                   "effective_at_cutoff means the ledger supports that revision at history_as_of. "
                   "known_from and next_report_at describe when revisions were reported, not certain real-world validity dates. "
                   "previous_recalled_at is the prior retrieval instant, not evidence of truth; recalled_at is this retrieval instant. "
                   "Use temporal_reference.as_of for the requested perspective. Do not treat a newer unrelated event or more frequently recalled fact as a correction. "
                   "clarifications are subsequent direct user elaborations after an open question in this conversation; compare the original text using anchor_id.\n"
                   + ("In calendar_evidence, event_date is supported by the original statement; report_window only means the report was made in that period.\n"
                      if "calendar_window" in raw else "")
                   + caller_name + json.dumps({key: raw[key] for key in ("events", "clarifications", "claims", "current_address", "history", "history_as_of", "calendar_window", "temporal_reference")
                                 if key in raw}, ensure_ascii=False))
        return RetrievedMemory(context, raw, domains=("private",))

    def room_appointment(self, room, source_id, as_of=None):
        with self._store(PlatformIdentity("telegram", str(room.user_id)), room.session) as store:
            return next((item for item in store.current_claims("appointment", as_of, source_ids=(source_id,))
                         if item["source_id"] == source_id), None)

    def room_cancellation(self, room, source_id):
        with self._store(PlatformIdentity("telegram", str(room.user_id)), room.session) as store:
            return bool(store.claims_for_sources((source_id,), kind="cancel"))

    def room_boundaries(self, room):
        with self._store(PlatformIdentity("telegram", str(room.user_id)), room.session) as store:
            return store.current_claims("boundary")

    def consume_room_appointment(self, room, source_id, topic, now):
        with self._store(PlatformIdentity("telegram", str(room.user_id)), room.session) as store:
            return store.consume(source_id, topic, now)

    def retire_room_appointment(self, room, source_id, topic, now):
        with self._store(PlatformIdentity("telegram", str(room.user_id)), room.session) as store:
            return store.retire_appointment(source_id, topic, now)

    def source_was_forgotten(self, identity, session_id, source_id):
        with self._store(identity, session_id) as store:
            return store.source_was_forgotten(source_id)

    def has_withdrawn_sources(self, identity, session_id):
        with self._store(identity, session_id) as store:
            return store.has_withdrawn_sources()

    def delivered_source_text(self, identity, session_id, source_id):
        """Read the live human source, scoped to this owner and original audience."""
        with self._store(identity, session_id) as store:
            return store.source_text(source_id, self._speaker(identity, session_id))

    def forget_source(self, identity, session_id, source_id):
        with self._store(identity, session_id) as store:
            return store.forget_source(source_id)

    def recent_sources(self, identity, session_id):
        with self._store(identity, session_id) as store:
            return [(e.source_id, e.text) for e in reversed(store.events()[-8:])]

    async def stats(self, identity, *, session_id=None):
        with self._store(identity, session_id) as store:
            return {self.backend_name: {"events": len(store.events()), "active_boundaries": len(store.current_claims("boundary"))}}
