"""A deadline-driven owner of one authenticated desktop's presentation."""
import asyncio
from dataclasses import dataclass
from datetime import datetime
import logging
import random
import time
from uuid import uuid4
from packages.plugins.psychology.touch import appraise_touch
from services.perception.attention import SKILLS
from services.perception.exploration import Exploration, VisualQuestion
from services.perception.session import ScreenAwareness
from services.perception.control import PerceptionControl

from .behavior import ActionDirector, BEHAVIORS
from .cognition import Cognition
from .model import Decision
from .speech import AutonomousSpeech, LINES, SpeechPolicy, system_do_not_disturb
from .store import AutonomyStore
from .visual_reasoning import VisualReasoning
from services.perception.activity_memory import ObservationRecorder

OWNER = "desktop:local"
LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class SpeechIntent:
    name: str
    importance: float
    observed: float
    question: VisualQuestion | None = None
    note_id: str | None = None
    live_text: str | None = None
    emotion: str = "neutral"
    journal_version: int | None = None


class DesktopAutonomy:
    def __init__(self, path, bus, voice, *, clock=time.time, rng=None, provider=None,
                 dnd=system_do_not_disturb, psychology=None, mind=None):
        self.clock, self.bus, self.dnd = clock, bus, dnd
        self.psychology = psychology
        self.character_control = mind
        self.mind = mind if mind and mind.mode != "legacy" else None
        self.presentation = None
        if mind is not None and mind.active:
            from services.mind.presentation import MindPresentation
            self.presentation = MindPresentation(mind)
        self.prepared_note = self.executing_note = None
        self.store = AutonomyStore(path, clock=clock)
        self.current_goal = self.store.snapshot(OWNER)["current_goal"] or "survey"
        self.settings = self.store.get_settings(OWNER)
        self.director = ActionDirector(rng or random.Random())
        self.cognition = Cognition(self.store, OWNER, provider, clock=clock)
        self.speech = AutonomousSpeech(voice)
        self.speech_policy = SpeechPolicy(path.with_name("speech.sqlite"))
        self.changed = asyncio.Event()
        self.exploration = Exploration(clock, bus.publish, self._record_skill)
        self.screen = ScreenAwareness(self.exploration, bus.publish, self.changed.set, on_drop=self._drop_screen_speech)
        self.visual_reasoning = VisualReasoning(self.screen, clock, self._prior_screen_activity)
        self.activity_recorder = ObservationRecorder()
        self.screen.on_observation = self._screen_observed
        self.local_control = PerceptionControl(self.store.path.parent, self._local_screen_request)
        self.screen_options = self.store.screen_scope(OWNER)
        self.last_spontaneous_speech = self.store.last_spontaneous(OWNER)
        self.screen_client = False
        self.speaking = None
        self.considered_view = None
        self.next_question_at = 0.
        self.next_share_check = 0.
        self.touch_response = None
        self.last_touch = -1e20
        self.capabilities = set()
        self.busy = True  # Wait for the actual UI's first presence report.
        self.audio_allowed = False
        self.chat_busy = False
        self.active = None
        self.executing = None
        self.started_at = 0.
        self.began = False
        self.prepared = None
        self.next_action = clock() + 4
        self.deadline = 0.
        last = self.store.presentation_context(OWNER)
        self.last_interaction = last["interaction_at"]
        self.emotion, self.intensity = last["emotion"], last["intensity"]
        self.revision = last["revision"]
        self.intent = None
        self.thinking = None
        self.saying = None
        self.next_speech_check = 0.
        self.maintenance = None
        self.next_maintenance = 0.
        self.next_think = clock() + 20
        self.worker = None
        self._detach_mind = None
        self.closed = False

    def _thought_changed(self):
        self.next_share_check = 0.
        self.changed.set()

    async def start(self, actions, *, background=True):
        self.capabilities = set(actions) & BEHAVIORS.keys()
        self.store.recover(OWNER)
        if self.presentation and self._detach_mind is None:
            self._detach_mind = self.mind.on_commit(self._thought_changed)
        await self.bus.publish("autonomy.settings", **self.settings)
        if background:
            self.worker = asyncio.create_task(self.run(), name="desktop-autonomy")

    async def update_capabilities(self, actions):
        self.capabilities = set(actions) & BEHAVIORS.keys()
        if self.executing and self.executing.action not in self.capabilities:
            await self._cancel_motion("capability_lost")
        if self.prepared and self.prepared.action not in self.capabilities:
            self.prepared = None
        self.changed.set()

    async def visual_capabilities(self, skills):
        self.exploration.skills = set(skills) & set(SKILLS)
        if not self.screen_client:
            self.screen_client = True
            await self.bus.publish("autonomy.perception.status", state="off", detail="", scope=self.screen_options)
            try:
                await self.local_control.start()
            except OSError:
                LOGGER.info("Local screen control socket unavailable; desktop controls remain active")
        if self.exploration.active and self.exploration.active["skill"] not in self.exploration.skills:
            await self.exploration.interrupt("capability_lost")

    def _record_skill(self, kind, data):
        self.store.record_skill(OWNER, kind, data)

    def _screen_observed(self):
        if self.closed or self.screen.state != "active" or not self.settings["enabled"]:
            return
        if self.settings["remember_screen_activity"]:
            for evidence in self.activity_recorder.observe(self.exploration.world, self.clock()):
                if self.store.remember_screen_activity(OWNER, evidence) and self.mind:
                    from packages.protocol.contracts.screen_activity import ACTIVITY_LABELS
                    day = datetime.fromtimestamp(evidence.observed_at).astimezone().date()
                    self.mind.store.append_event("desktop.activity", f"{day}.{evidence.kind}", "screen.corroborated",
                                                 f"{ACTIVITY_LABELS[evidence.kind]}が繰り返し見えていた。")
                    self.mind.wake()
        if self.settings["daily_llm_budget"] and self.visual_reasoning.new_evidence():
            self._offer("screen.changed")

    def _prior_screen_activity(self):
        if self.settings["remember_screen_activity"]:
            return self.store.recent_screen_activity(OWNER)
        return None

    async def _local_screen_request(self, verb):
        if self.closed:
            return {"state":"off"}
        if verb == "voice-status":
            return self.speech.voice.diagnostics()
        if verb in {"remember-on", "remember-off"}:
            await self.control("autonomy.configure", dict(self.settings, remember_screen_activity=verb == "remember-on"))
        elif verb != "status" and not (verb == self.screen_options["source"] and self.screen.state in {"active","requesting"}):
            options = dict(self.screen_options)
            options.update(operation="start" if verb in {"monitor","window"} else verb)
            if options["operation"] == "start":
                options["source"] = verb
            await self.control("autonomy.perception.configure", options)
        world = self.exploration.world
        target = world.objects.get(self.exploration.target)
        gate = self.speech_policy.status(self.settings, **await self._speech_conditions())
        role = {"mode": self.character_control.mode if self.character_control else "legacy"}
        if self.mind and self.mind.store:
            state = self.mind.store.snapshot()
            role.update(outcome=self.mind.last_outcome, has_focus=state.focus is not None,
                        version=state.version, next_wake=state.next_wake)
        return {"state": self.screen.state, "detail": self.screen.detail,
                "display_mapped": bool(self.screen.portal and self.screen.portal.display),
                "objects": len(world.objects), "last_observation": world.last_observation,
                "current_goal": "examine" if target else self.current_goal,
                "attention_target": target.id if target else None,
                "active_skill": (self.exploration.active or {}).get("skill"), "metrics":dict(self.screen.measurements),
                "speech_gate": gate, "remember_screen_activity":self.settings["remember_screen_activity"],
                "visual_intention":self.visual_reasoning.current(),
                "local_visual_decisions":self.visual_reasoning.accepted,
                "daily_decision_calls":self.store.decision_calls_today(OWNER),
                "daily_decision_budget":self.settings["daily_llm_budget"],
                "character":role,
                "last_spontaneous_speech": self.last_spontaneous_speech}

    def live_speech_observation(self):
        """Offer Core a consent-scoped inspection when it next deliberates, without recording the view."""
        if (self.closed or self.blocked() or self.settings["remember_screen_activity"] or self.settings["silent"]
                or not self.audio_allowed or self.screen.state != "active" or self.speaking or self.intent):
            return None
        subject = self.exploration.initiative()
        if subject is None:
            return None
        obj = self.exploration.world.objects[subject.target_id]
        signature = (self.screen.generation, obj.kind, obj.appearance)
        if signature != self.considered_view:
            return subject, signature
        return None

    def finish_live_observation(self, view, note, version):
        # Recheck the exact live subject after model I/O. The entire proposal stays in memory.
        if self.live_speech_observation() != view:
            return False
        subject, self.considered_view = view
        if note and note.utterance:
            self.intent = SpeechIntent("mind_share", .70, self.clock(), question=subject,
                                       live_text=note.utterance, emotion=note.emotion, journal_version=version)
            self.changed.set()
        return True

    async def _drop_screen_speech(self):
        self.considered_view = None
        self.activity_recorder.reset()
        self.visual_reasoning.reset()
        self.store.discard_screen_signal(OWNER)
        if self.intent and self.intent.question:
            self.intent = None
        if self.speaking and self.speaking.question:
            await self._stop_speech()

    def affect(self):
        if self.touch_response and self.clock() < self.touch_response[2]:
            return self.touch_response[:2]
        return self.emotion, self.intensity

    def blocked(self):
        return self.closed or not self.settings["enabled"] or self.settings["busy"] or self.busy or self.chat_busy

    def _social_event(self, name, importance, fact, source_id=None):
        if not self.settings["enabled"]:
            return
        if self.presentation:
            # A verified occurrence is input to the character, never an instruction to speak.
            self.mind.store.append_event("desktop.presence", source_id or uuid4().hex, name, fact)
            self.mind.wake()
        else:
            self._speech_intent(name, importance)

    def _speech_intent(self, name, importance, *, question=None):
        if not self.intent or importance >= self.intent.importance:
            self.intent = SpeechIntent(name, importance, self.clock(), question)

    async def _speech_conditions(self):
        dnd = await self.dnd()
        return dict(busy=self.blocked(), audio_allowed=self.audio_allowed, system_dnd=dnd,
                    now=datetime.fromtimestamp(self.clock()).astimezone())

    def _question_current(self, intent):
        return not intent.question or (self.screen.state == "active" and self.exploration.is_current(intent.question))

    def _offer(self, event, data=None):
        if self.presentation and event != "screen.changed":
            # The role scheduler owns general deliberation. Only grounded screen
            # signals go to the renderer's short-lived visual specialist.
            self.mind.wake()
            return
        self.cognition.offer(event, data)
        self.next_think = min(self.next_think, self.clock() + 0.25)
        self.changed.set()

    async def _stop_speech(self):
        if self.saying and not self.saying.done():
            task = self.saying
            try:
                await self.speech.cancel()
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.saying = None
        self.speaking = None

    async def _check_speech_permission(self):
        if self.saying and not self.saying.done():
            self.next_speech_check = self.clock() + 2
            allowed, _ = self.speech_policy.allowed_now(self.settings, **await self._speech_conditions())
            if self.speaking and self.speaking.note_id and not self.mind.store.speech_current(self.speaking.note_id):
                allowed = False
            if self.speaking and self.speaking.live_text and not self._live_sources_current(self.speaking):
                allowed = False
            if not allowed:
                await self._stop_speech()

    async def _cancel_motion(self, reason, *, notify=True):
        self.prepared = None
        self.prepared_note = None
        if self.active:
            action_id = self.active
            if self.executing_note:
                self.presentation.record_result(action_id, self.executing.action, "interrupted")
                self.executing_note = None
            self.active = None
            self.executing = None
            self.began = False
            self.store.finish_action(OWNER, action_id, "interrupted", detail=reason)
            if notify:
                await self.bus.publish("autonomy.cancel", id=action_id)

    async def interrupt(self, reason):
        self.changed.set()
        self.intent = None
        self.next_action = self.clock() + 6
        await self.exploration.interrupt(reason, delay=6.)
        await self._cancel_motion(reason)
        await self._stop_speech()
        if self.thinking:
            self.thinking.cancel()
            await asyncio.gather(self.thinking, return_exceptions=True)
            self.thinking = None
        self.store.discard_intentions(OWNER)

    async def user_interaction(self):
        now = self.clock()
        away = now - self.last_interaction if self.last_interaction else 0
        self.last_interaction = now
        if away >= 2 or away == 0:
            self.store.log_event(OWNER, "user.interaction")
        await self.interrupt("user")
        if away > 1800:
            self._offer("welcome_back")
            self._social_event("welcome_back", 0.74, "しばらく間を置いて、相手からまた反応があった。")

    async def control(self, kind, payload):
        if kind == "autonomy.speech.status.request":
            # Opening the panel pauses performances. Report what would apply
            # with only that panel dismissed, without changing real presence.
            conditions = await self._speech_conditions()
            conditions["busy"] = self.closed or self.chat_busy or payload["other_interaction"]
            reason = self.speech_policy.status(self.settings, **conditions)
            await self.bus.publish("autonomy.speech.status", reason=reason)
            return
        if kind == "autonomy.perception.configure" and self.screen_client:
            if payload["operation"] == "start" and not self.settings["enabled"]:
                await self.screen.status("off", "請先啟用自主模式。")
            else:
                if payload["operation"] == "start":
                    from services.perception.pipewire_reader import rectangle
                    try:
                        rectangle(payload["region"])
                    except ValueError:
                        await self.screen.stop("denied")
                        return
                    self.screen_options = self.store.screen_scope(OWNER, {k:payload[k] for k in
                                                    ("source","region","excluded_apps")})
                await self.screen.configure(payload)
        elif kind == "autonomy.touch" and self.screen_client:
            # Animation feedback has already happened in Godot's input callback.
            if not self.settings["enabled"] or self.clock() - self.last_touch < .35:
                return
            self.last_touch = self.last_interaction = self.clock()
            emotion, strength, duration = appraise_touch(payload["kind"], payload["reaction"], payload["focused"])
            self.touch_response = emotion, strength, self.clock()+duration
            self.store.log_event(OWNER, "user.interaction", data={"kind": payload["kind"]})
            self.store.log_event(OWNER, "psychology.touch", data={**payload, "emotion":emotion})
            await self.interrupt("touch")
            self._offer("user_interaction", {"emotion":emotion, "intensity":strength})
            if payload["focused"] and payload["reaction"] == "startled" and not self.blocked():
                self._social_event("touch_startled", .72, "触れられて、私は驚いた。")
        elif kind == "autonomy.configure":
            previous_memory = self.settings["remember_screen_activity"]
            self.settings = self.store.set_settings(OWNER, **payload)
            if self.mind:
                self.mind.settings_changed(self.settings)
            if previous_memory != self.settings["remember_screen_activity"]:
                self.activity_recorder.reset(self.clock())
                self.screen.discard_buffered_frames()
                if self.character_control and not self.settings["remember_screen_activity"]:
                    self.character_control.revoke_screen_activity()
            self.next_question_at = 0.
            if not self.settings["enabled"] and self.screen.state in {"active","requesting"}:
                await self.screen.stop()
            if self.blocked():
                await self.interrupt("settings")
            else:
                await self._check_speech_permission()
            await self.bus.publish("autonomy.settings", **self.settings)
        elif kind == "autonomy.presence":
            self.busy, self.audio_allowed = payload["busy"], payload["audio_allowed"]
            if self.busy:
                await self.interrupt("interaction")
            elif not self.audio_allowed:
                self.intent = None
                await self._stop_speech()
        elif kind == "autonomy.result":
            if self.exploration.receipt(payload):
                self.changed.set()
                return
            was_audible = self.speech.audible
            if self.speech.result(payload):
                if not was_audible and self.speech.audible and self.speech_policy.heard(payload["id"], self.clock()):
                    if self.speaking and self.speaking.question:
                        self.exploration.delivered(self.speaking.question)
                return
            if payload["id"] != self.active:
                return
            status = payload["status"]
            if status == "started":
                self.began = True
            else:
                if status == "completed" and not self.began:
                    return
                self.store.finish_action(OWNER, self.active, status,
                                         detail=payload.get("detail","")[:120], verified=self.began and status=="completed")
                if self.executing_note:
                    self.presentation.record_result(self.active, self.executing.action, status)
                    self.executing_note = None
                self.active, self.executing, self.began = None, None, False
                self.next_action = self.clock() + 1
                if status == "unavailable":
                    self._offer("action_unavailable")
        self.changed.set()

    async def observe(self, event):
        kind, payload = event["type"], event["payload"]
        if kind == "avatar.state":
            self.chat_busy = payload["state"] != "idle"
            if self.chat_busy:
                await self.interrupt("chat")
        elif kind in {"avatar.emotion", "avatar.behavior"}:
            emotion = payload["emotion"]
            strength = payload.get("intensity", 0.0 if emotion == "neutral" else 0.65)
            if self.emotion != emotion or abs(strength - self.intensity) >= 0.1:
                self.emotion = emotion
                self.intensity = strength
                self.store.log_event(OWNER, "psychology.emotion", data={"emotion":emotion, "intensity":strength})
                self._offer("psychology_changed", {"emotion":emotion,"intensity":strength})
        elif kind in ("agent.task_completed", "agent.task_failed") and payload.get("notify"):
            self._offer(kind.removeprefix("agent."))
            if kind == "agent.task_completed" and not self.blocked():
                self._social_event("task_completed", 0.95, "作業の完了通知が届いた。", payload.get("task_id"))
        else:
            return
        self.changed.set()

    def _live_sources_current(self, intent):
        return (self.screen.state == "active" and not self.settings["remember_screen_activity"]
                and self.mind.store.current_version() == intent.journal_version)

    async def _say(self, intent):
        token = uuid4().hex
        status = "interrupted"
        reserved = False
        retry = 30.
        spoken = {}
        claimed = False

        async def still_permitted():
            nonlocal status
            allowed, reason = self.speech_policy.allowed_now(self.settings, **await self._speech_conditions())
            if not allowed:
                status = reason
                return False
            if not self.speech.audible and not self._question_current(intent):
                status = "target_changed"
                return False
            if intent.live_text and not self._live_sources_current(intent):
                status = "source_changed"
                return False
            if intent.note_id and not self.mind.store.speech_current(intent.note_id):
                status = "source_changed"
                return False
            return True

        try:
            conditions = await self._speech_conditions()
            if not self._question_current(intent):
                status = "target_changed"
                return
            reserved, reason, retry = self.speech_policy.reserve(token, intent.name, self.settings,
                                                                 importance=intent.importance, **conditions)
            if not reserved:
                status = reason
                return
            emotion = {"welcome_back": "happy", "task_completed": "happy", "check_in": "soft",
                       "touch_startled": "surprised"}.get(intent.name, "neutral")
            if intent.live_text:
                if not self._live_sources_current(intent):
                    status = "source_changed"
                    return
                spoken["shared_text"] = intent.live_text
                emotion = intent.emotion
            if intent.note_id:
                note = self.mind.store.speech_note()
                if not note or note.id != intent.note_id or not self.mind.store.claim_speech(note.id, token):
                    status = "source_changed"
                    return
                claimed = True
                spoken["shared_text"] = note.utterance or note.text
                emotion = note.emotion
            strength = 0.0 if emotion == "neutral" else 0.75
            result = await self.speech.speak(token, intent.name, emotion=emotion, intensity=strength,
                                             before_playback=still_permitted, **spoken)
            if status == "interrupted":
                status = result
        finally:
            if reserved:
                self.speech_policy.release(token)
            if intent.question and status not in {"completed", "target_changed"}:
                self.next_question_at = self.clock() + max(5., retry or 30.)
            if intent.note_id:
                self.next_share_check = self.clock() + max(5., retry or 30.)
                if claimed:
                    terminal = status if status in {"completed", "unavailable", "failed"} else "interrupted"
                    self.mind.store.record_execution_result(token, "speak", terminal, channel="speech")
            receipt = {"id":token,"intent":intent.name,"status":status}
            if status == "completed" and intent.name in LINES:
                receipt["text"] = LINES[intent.name]
            self.store.log_event(OWNER, "speech.result", data=receipt)
            if status == "completed":
                self.last_spontaneous_speech = self.store.last_spontaneous(OWNER)
            self.speaking = None
            self.changed.set()

    async def _maintain(self):
        try:
            await asyncio.to_thread(self.store.flush_experiences, OWNER)
            if self.psychology:
                revision = await asyncio.to_thread(self.psychology)
                if isinstance(revision, int) and revision != self.revision:
                    self.revision = revision
                    self.store.log_event(OWNER, "psychology.revision", data={"revision": revision})
                    self._offer("psychology_changed", {"revision":revision})
        except Exception:
            LOGGER.exception("Autonomy maintenance deferred")

    async def tick(self):
        """One evaluated deadline. Tests advance an injected clock through this same method."""
        now = self.clock()
        if now >= self.next_speech_check:
            await self._check_speech_permission()
        if now >= self.next_maintenance and (not self.maintenance or self.maintenance.done()):
            self.next_maintenance = now + 60
            self.maintenance = asyncio.create_task(self._maintain())
        if self.blocked():
            return
        if self.thinking and self.thinking.done():
            if not self.thinking.cancelled():
                decision = self.thinking.result()
                if decision:
                    self.next_think = now + decision.next_evaluation
                    if (self.executing and self.executing.interruptible and self.began
                            and now-self.started_at >= 2 and decision.action != self.executing.action
                            and min(decision.priority, 60) >= self.executing.priority + 15
                            and decision.attention in BEHAVIORS[decision.action].targets
                            and decision.action in self.director.candidates(self.capabilities, self.store.snapshot(OWNER), now)):
                        await self._cancel_motion("higher_priority")
                        self.next_action = now
            self.thinking = None
        # Reserve the last shared decision for the character. A changing screen alone cannot spend it.
        visual_budget = self.settings["daily_llm_budget"] - int(self.presentation is not None)
        if visual_budget > 0 and self.thinking is None and now >= self.next_think:
            self.next_think = now + 60
            goal = self.current_goal if self.current_goal in {"survey", "unwind", "keep_company"} else "survey"
            self.thinking = asyncio.create_task(self.cognition.decide(sorted(self.capabilities), context={
                "llm_budget":visual_budget, "emotion":self.affect()[0], "revision":self.revision,
                "local_goal":goal}, visual_reasoning=self.visual_reasoning, visual_only=self.presentation is not None))
            self.thinking.add_done_callback(lambda _task: self.changed.set())
        intention = self.visual_reasoning.current()
        voice_free = not self.saying or self.saying.done()
        if (self.presentation and voice_free and self.audio_allowed and not self.settings["silent"]
                and now >= self.next_share_check):
            self.next_share_check = now + 5.
            note = self.mind.store.speech_note()
            if note and (not self.intent or self.intent.importance < .70):
                self.intent = SpeechIntent("mind_share", .70, now, note_id=note.id)
        if (not self.presentation and voice_free and self.screen.state == "active" and self.audio_allowed
                and not self.settings["silent"] and now >= self.next_question_at and intention in {None, "ask"}):
            previous = self.last_spontaneous_speech
            avoid = previous["intent"] if previous and now - previous["at"] < 7200 else None
            question = self.exploration.initiative(ignored_intent=avoid)
            if question and (intention is None or question.target_id == self.visual_reasoning.target):
                self._speech_intent(question.intent, .78, question=question)
        if self.intent and voice_free:
            intent = self.intent
            self.intent = None
            if now - intent.observed < 90 and self.audio_allowed and not self.settings["silent"]:
                self.speaking = intent
                self.saying = asyncio.create_task(self._say(intent))
                self.next_speech_check = now + 2
        if self.screen.state == "active":
            if self.speaking and self.speaking.question:
                subject = self.exploration.world.objects.get(self.speaking.question.target_id)
                heard = self.speech.active_id is not None and self.speech.audible
                if subject and (heard or self._question_current(self.speaking)):
                    # Finish this inspection while the question is being voiced. Starting
                    # another inspection here would have the pet abandon its own subject.
                    if self.exploration.target == subject.id:
                        await self.exploration.drive(subject)
                    return
            goal = self.executing.goal if self.executing else self.current_goal
            target = self.exploration.candidate(self.affect()[0], goal, intention == "give_space",
                                                 preferred=self.visual_reasoning.target if intention else None)
            if target and self.exploration.skills and now >= self.exploration.until:
                await self._cancel_motion("visual_interest")
            if await self.exploration.drive(target):
                return
        if self.active:
            if now >= self.deadline:
                await self._cancel_motion("renderer_timeout")
                self.next_action = now + 5
            return
        if now < self.next_action:
            return
        if self.prepared is None:
            available = self.capabilities
            if self.screen_client:
                # Destination-based walking is issued by the skill planner after grounding a target.
                available = available - {"walk"}
            if self.presentation is None:
                self.store.plan(OWNER, available)
            snapshot = self.store.snapshot(OWNER)
            if self.presentation:
                eligible = self.director.candidates(available, snapshot, now)
                self.prepared_note, model = self.presentation.preference(eligible)
                snapshot["plan"] = None
            else:
                decisions = [Decision.model_validate(row) for row in snapshot["pending_intentions"]]
                model = max(decisions, key=lambda row:row.priority, default=None)
            self.prepared = self.director.choose(available, snapshot, now, self.affect()[0],
                                                now-self.last_interaction if self.last_interaction else 1000, model)
            self.next_action = now + (BEHAVIORS[self.prepared.action].preparation if self.prepared else 10)
            return
        choice, self.prepared = self.prepared, None
        note_id, self.prepared_note = self.prepared_note, None
        action_id = uuid4().hex
        if note_id and not self.mind.store.claim_activity(note_id, action_id):
            self.next_action = now
            return
        if not self.store.start_action(OWNER, choice.action, execution_id=action_id, follow_plan=self.presentation is None,
                                      context={"goal":choice.goal,"attention":choice.target,"duration":choice.duration}):
            if note_id:
                self.presentation.record_result(action_id, choice.action, "unavailable")
            self.next_action = now + 5
            return
        self.active, self.executing, self.began = action_id, choice, False
        self.executing_note = note_id
        self.current_goal = choice.goal
        self.started_at = now
        self.deadline = now + choice.duration + 8
        await self.bus.publish("autonomy.perform", id=action_id, action=choice.action, target=choice.target,
                               duration=choice.duration, priority=choice.priority, interruptible=choice.interruptible)

    def delay(self):
        deadlines = [self.clock() + 60]
        if self.saying and not self.saying.done():
            deadlines.append(self.next_speech_check)
        if self.maintenance is None or self.maintenance.done():
            deadlines.append(self.next_maintenance)
        if not self.blocked():
            if self.screen.state == "active" and self.next_question_at > self.clock():
                deadlines.append(self.next_question_at)
            if self.screen.state == "active" and self.exploration.world.objects and self.clock() < self.exploration.until:
                deadlines.append(self.exploration.until)
            if self.exploration.active:
                deadlines.append(self.exploration.deadline)
            elif not (self.speaking and self.speaking.question):
                deadlines.append(self.deadline if self.active else self.next_action)
            if self.settings["daily_llm_budget"] > int(self.presentation is not None) and not self.thinking:
                deadlines.append(self.next_think)
        return max(0.05, min(60., min(deadlines)-self.clock()))

    async def run(self):
        while not self.closed:
            self.changed.clear()
            try:
                await self.tick()
                await asyncio.wait_for(self.changed.wait(), self.delay())
            except TimeoutError:
                pass
            except Exception:
                LOGGER.exception("Autonomous presentation suspended for five seconds")
                await asyncio.sleep(5)

    async def close(self):
        self.closed = True
        if self._detach_mind:
            self._detach_mind()
            self._detach_mind = None
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
        await self.local_control.close()
        await self.screen.stop("off", notify=False, connected=False)
        await self._cancel_motion("disconnect", notify=False)
        jobs = [task for task in (self.thinking, self.saying) if task]
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        await self.cognition.close()
        if self.maintenance:
            await self.maintenance
