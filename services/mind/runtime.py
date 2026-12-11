"""One persistent character decision writer, independent of renderer connections."""
from __future__ import annotations

import asyncio
from hashlib import sha256
import json
import logging
import math
import os
from pathlib import Path
import shlex
import sqlite3
import threading
import time
from uuid import uuid4

from services.autonomy.store import AutonomyStore
from services.core.chatbot.utils.logger import setup_logger

from .capabilities import general_conditions, inventory
from .deliberation import LocalThoughtModel, build_context, read_proposal, role_background
from .model import ResearchRequest
from .proactive_policy import ProactiveCandidate, ProactiveNotebook
from .research import MAX_RESEARCH_STEPS, research_step, research_tools
from .store import MindStore
from .scheduled_work import ScheduledWork, ScheduledText, WorkResult, DIALOGUE_TASK_KINDS, SELF_WAKE_KINDS
from .work_evidence import WorkEvidence

LOG = setup_logger(__name__)


DEFAULT_MIN_INTERVAL_SECONDS = 300.0


def _default_min_interval() -> float:
    raw = os.getenv("ANGELA_MIND_MIN_INTERVAL", "").strip()
    if not raw:
        return DEFAULT_MIN_INTERVAL_SECONDS
    value = float(raw)
    if not math.isfinite(value) or value < 0:
        raise ValueError("ANGELA_MIND_MIN_INTERVAL must be a nonnegative finite number")
    return value


class MindRuntime:
    def __init__(self, home, *, mode="active", owner="desktop:local", provider=None, clock=time.time,
                 timeout=45., min_interval=None, retry_delay=30., work_provider=None,
                 sandbox_gateway=None, on_sandbox_approval=None, memory_notes=None):
        if min_interval is None:
            min_interval = _default_min_interval()
        if mode not in {"legacy", "shadow", "active"}:
            raise ValueError("Unknown character core mode")
        if (not all(math.isfinite(v) for v in (timeout, min_interval, retry_delay))
                or timeout <= 0 or min_interval < 0 or retry_delay <= 0):
            raise ValueError("Invalid character clock policy")
        self.home, self.owner, self.mode = Path(home), owner, mode
        self.provider = provider if provider is not None else LocalThoughtModel()
        self.clock, self.timeout = clock, timeout
        self.min_interval, self.retry_delay = min_interval, retry_delay
        self.store = self.budget = self._canonical = self.work = self.proactive = None
        self.work_provider = work_provider if work_provider is not None else ScheduledText()
        self.sandbox_gateway = sandbox_gateway
        self.on_sandbox_approval = on_sandbox_approval
        self.memory_notes = memory_notes
        self._character_background = ""
        self._writer = self._closed = self._stepping = False
        self.renderer = None
        self._step_finished = asyncio.Event()
        self._step_finished.set()
        self._foreground = set()
        self._foreground_idle = threading.Event()
        self._foreground_idle.set()
        self._listeners = set()
        self._epoch = 0
        self._changed = asyncio.Event()
        self._worker = self._provider_job = None
        self.last_outcome = "not_started"

    @property
    def active(self):
        return self._writer and self.mode == "active" and not self._closed

    async def start(self, *, background=True):
        if self._closed:
            raise RuntimeError("A closed character runtime cannot be restarted")
        if self._writer:
            return self.mode != "legacy"
        self._canonical = MindStore(self.home / "mind.sqlite", owner=self.owner, clock=self.clock)
        if not self._canonical.acquire_writer():
            self.last_outcome = "standby"
            return False
        self._writer = True
        try:
            self._canonical.switch_mode(self.mode)
            if self.mode == "legacy":
                self.last_outcome = "legacy"
                return False
            self.store = self._canonical
            if self.mode == "shadow":
                self.store = MindStore(self.home / "mind-shadow.sqlite", owner=self.owner, clock=self.clock)
                self.store.switch_mode("shadow")
            self.budget = AutonomyStore(self.home / "state.sqlite", clock=self.clock)
            if self.active:
                self.work = ScheduledWork(self.home / "scheduled-work.sqlite", clock=self.clock)
                self.work.recover_self_wakes()
                self.proactive = ProactiveNotebook(self.home / "proactive-notes.sqlite", clock=self.clock)
            if self.active:
                try:
                    self.store.import_legacy(self.budget.path)
                except sqlite3.OperationalError as exc:
                    LOG.warning("Character history import deferred (%s)", type(exc).__name__)
            revision, background_text = role_background()
            self._character_background = background_text
            self.store.append_event("character.profile", revision, "identity.profile", background_text,
                                    audience="shareable")
            self.last_outcome = "ready"
            if background:
                self.start_background()
        except BaseException:
            self._canonical.release_writer()
            self._writer = False
            raise
        return True

    def start_background(self):
        """Start the bounded scheduler only after local consent/settings are initialized."""
        if self._writer and self.mode != "legacy" and not self._closed and self._worker is None:
            self._worker = asyncio.create_task(self._run(), name="character-mind")

    def wake(self):
        self._changed.set()

    def self_capabilities(self):
        if self.budget is None or self.store is None:
            return {}
        settings = self.budget.get_settings(self.owner)
        remaining = self.budget.decision_calls_today(self.owner) < settings["daily_llm_budget"]
        return inventory(settings, self.renderer, budget_available=remaining)

    async def consider_feature(self, question, *, reconsider=False):
        """Use the same character, budget and verified evidence for an explicit desktop question."""
        if not self.active or question not in {"preference", "extension"}:
            return None
        while self._stepping:
            await self._step_finished.wait()
        extension_only = question == "extension"
        existing = self.store.feature_preference(extension_only=extension_only)
        if self._closed:
            return None
        if existing and not reconsider:
            choice = existing.feature_preference
            current = self.self_capabilities().get(choice.capability, {})
            if choice.extension or current.get("status") in {"available", "conditional"}:
                return existing
        await self._run_step(question)
        chosen = self.store.feature_preference(extension_only=extension_only)
        # A failed or declined reconsideration cannot make the old choice look freshly reaffirmed.
        return None if existing and chosen and chosen.id == existing.id else chosen

    def on_commit(self, callback):
        if callback not in self._listeners and len(self._listeners) >= 32:
            raise RuntimeError("Too many character listeners")
        self._listeners.add(callback)
        return lambda: self._listeners.discard(callback)

    def _notify_commit(self):
        for listener in tuple(self._listeners):
            try:
                listener()
            except Exception as error:
                LOG.warning("Character listener unavailable (%s)", type(error).__name__)

    def settings_changed(self, settings):
        if not self._permitted(settings):
            self._interrupt_inference()
        self.wake()

    def revoke_dialogue(self, source_id):
        """Honor forgetting in every previously used mode, including a currently inactive journal."""
        for store in self._journals():
            store.revoke("desktop.dialogue", source_id)
            if not source_id.endswith(":reply"):
                store.revoke("desktop.dialogue", f"{source_id}:reply")
        self._interrupt_inference()
        self._notify_commit()
        self.wake()

    def revoke_screen_activity(self):
        for store in self._journals():
            store.revoke_producer("desktop.activity")
        self._interrupt_inference()
        self._notify_commit()
        self.wake()

    def _journals(self):
        for filename in ("mind.sqlite", "mind-shadow.sqlite"):
            path = self.home / filename
            if self.store is not None and self.store.path == path:
                yield self.store
            elif self._canonical is not None and self._canonical.path == path:
                yield self._canonical
            elif path.is_file():
                yield MindStore(path, owner=self.owner, clock=self.clock)

    def enter_foreground(self, session_id):
        if session_id not in self._foreground:
            self._foreground.add(session_id)
            self._foreground_idle.clear()
            self._interrupt_inference()
        self.wake()

    def _interrupt_inference(self):
        self._epoch += 1
        if self._provider_job:
            self._provider_job.cancel()

    def leave_foreground(self, session_id):
        self._foreground.discard(session_id)
        if not self._foreground:
            self._foreground_idle.set()
        self.wake()

    @property
    def foreground_active(self) -> bool:
        return bool(self._foreground)

    def wait_for_foreground_idle(self, timeout_seconds: float) -> bool:
        """Thread-safe wait used by on-demand background/Guardian launches to yield to foreground generation."""
        return self._foreground_idle.wait(timeout=max(0.0, float(timeout_seconds)))

    def _may_run(self):
        return self._writer and not self._closed and self.store is not None and not self._foreground

    def _permitted(self, settings=None):
        if settings is None:
            settings = self.budget.get_settings(self.owner)
        return settings["enabled"] and not settings["busy"] and settings["daily_llm_budget"] > 0

    def _sandbox_workspace_context(self) -> dict[str, object] | None:
        gateway = self.sandbox_gateway
        if gateway is None:
            return None
        try:
            gateway.runner.verify()
        except Exception:
            return None
        return {
            "cwd": str(gateway.default_writable_root),
            "approval_mode": gateway.approval_mode.value,
            "network_mode": "restricted",
        }

    async def _execute_background_sandbox(self, cmd) -> None:
        """Execute a background deliberation's sandbox command strictly through SandboxGateway."""
        gateway = self.sandbox_gateway
        if gateway is None or not self.active or not self._may_run() or not self._permitted():
            return
        task_id = "mind-" + sha256(self.owner.encode("utf-8")).hexdigest()[:24]
        execution_id = f"{task_id}-{uuid4().hex[:10]}"
        cmd_preview = " ".join(shlex.quote(str(a)) for a in cmd.argv)
        try:
            event = await asyncio.to_thread(
                gateway.propose,
                task_id,
                execution_id,
                list(cmd.argv),
                timeout_seconds=float(cmd.timeout_seconds),
            )
        except Exception as exc:
            self.store.append_event(
                "sandbox.gateway",
                execution_id,
                "sandbox.result",
                f"command={cmd_preview} status=denied reason={exc}"[:900],
                audience="shareable",
                foreground=True,
            )
            self.wake()
            return
        event_type = event.get("type")
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        if event_type == "tool.approval_requested":
            request_id = str(payload.get("request_id", ""))
            self.store.append_event(
                "sandbox.gateway",
                execution_id,
                "sandbox.approval_requested",
                f"command={cmd_preview} request_id={request_id} reason={cmd.reason}"[:900],
                audience="shareable",
            )
            if callable(self.on_sandbox_approval) and request_id:
                try:
                    from services.core.sandbox_dialogue_bridge import PendingSandboxApproval
                    self.on_sandbox_approval(
                        PendingSandboxApproval(
                            task_id=task_id,
                            execution_id=execution_id,
                            request_id=request_id,
                            preview=dict(payload),
                        ),
                        str(cmd.reason),
                    )
                except Exception as exc:
                    LOG.warning("Background sandbox approval hook failed (%s)", type(exc).__name__)
            return
        status = str(payload.get("status", "error"))
        exit_code = payload.get("exit_code")
        raw_out = str(payload.get("output", "")).strip()
        try:
            from services.core.chatbot.context_compaction import summarize_command_output
            bounded_out, _ = summarize_command_output(raw_out, max_tokens=256)
        except Exception:
            bounded_out = raw_out[:600]
        summary = f"command={cmd_preview} status={status} exit_code={exit_code}\n{bounded_out or '(no output)'}"
        self.store.append_event(
            "sandbox.gateway",
            execution_id,
            "sandbox.result",
            summary[:900],
            audience="shareable",
            foreground=True,
        )
        self.wake()

    def _stage_proactive_thought(self, prev_snapshot, note) -> None:
        if self.proactive is None or self.store is None or not note.utterance:
            return
        try:
            current_focus = self.store.snapshot().focus
            topic = (note.text.splitlines()[0] if note.text else "thought").strip()[:80] or "thought"
            trigger = "open_followup" if prev_snapshot.revisit else "context_shift"
            sources = ((current_focus,) if current_focus else ()) + tuple(note.links)
            self.proactive.stage_private_note(
                ProactiveCandidate(
                    topic=topic,
                    note=note.text[:1000],
                    offer_text=note.utterance.strip()[:240],
                    trigger=trigger,
                    confidence=0.85,
                    source_ids=sources[:8],
                )
            )
        except Exception as exc:
            LOG.warning("Could not stage proactive private note (%s)", type(exc).__name__)

    def _apply_scheduled_task(self, task) -> None:
        if self.work is None:
            return
        try:
            if task.action == "add" and task.goal:
                active_self = self.work.list(origin="self", status="active")
                if len(active_self) >= 8:
                    return
                self.work.add(
                    task.goal.strip(),
                    int(task.interval_seconds),
                    delay=float(task.delay_seconds),
                    kind="todo",
                    origin="self",
                )
                self.wake()
            elif task.action == "complete" and task.task_id:
                active_ids = {r["id"] for r in self.work.list(origin="self", status="active") if r["kind"] == "todo"}
                if task.task_id in active_ids:
                    self.work.complete(task.task_id)
        except Exception as exc:
            LOG.warning("Could not apply self-scheduled task (%s)", type(exc).__name__)

    def _dispatch_if_authorized(self):
        if self.active and self._may_run() and self._permitted():
            return self.store.apply_board_effects()
        return 0

    async def step(self):
        """Consume one due wake. No queued inference, renderer signal or new user input is required."""
        if self._stepping or not self._may_run():
            return False
        return await self._run_step()

    async def _run_step(self, feature_question=None):
        self._stepping = True
        self._step_finished.clear()
        try:
            return await self._step(feature_question)
        finally:
            self._stepping = False
            self._step_finished.set()

    async def _deliberate(self, context, tools, epoch):
        if tools:
            context.request["research_tools"] = tools
        pages = {}
        for step in range(MAX_RESEARCH_STEPS + 1):
            if tools and step == MAX_RESEARCH_STEPS:
                context.request["research_final"] = True
            raw = await asyncio.wait_for(self.provider(context.request), timeout=self.timeout)
            if not isinstance(raw, ResearchRequest):
                return raw
            if not tools or step == MAX_RESEARCH_STEPS:
                raise ValueError("Research is unavailable for this decision")
            if not self._may_run() or self._epoch != epoch or not self._permitted():
                raise asyncio.CancelledError
            await asyncio.wait_for(research_step(self.store, context, raw, pages), timeout=min(self.timeout, 20.))

    def _stage_self_wake(self, work):
        source = f"{work['id']}:{work['revision']}"
        evidence = WorkEvidence(self.work.path, clock=self.clock).context(work["id"])
        packet = {"task_id": work["id"], "goal": work["goal"], "prior_notes": work["checkpoint"][:1300]}
        if evidence:
            packet["owner_evidence"] = [{"id": item["id"], "text": item["content"][:350]} for item in evidence[:3]]
        return self.store.append_event("schedule.self", source, "wake.self", json.dumps(packet, ensure_ascii=False),
                                       audience="local" if evidence else "shareable")

    def _discard_stale_self_wakes(self, snapshot):
        valid = True
        if self.work is not None:
            for event in snapshot.events:
                if (event.producer, event.kind) != ("schedule.self", "wake.self") or event.id not in snapshot.pending_events:
                    continue
                task_id, revision = event.source_id.rsplit(":", 1)
                if not self.work.self_wake_current(task_id, int(revision)):
                    self.store.revoke("schedule.self", event.source_id)
                    valid = False
        return not valid

    async def _step(self, feature_question=None):
        settings = self.budget.get_settings(self.owner)
        # Owner-created reminders are deterministic and do not need an inference budget.
        if (not feature_question and self.work is not None and settings["enabled"]
                and not settings["busy"] and (reminder := (self.work.due(kind="reminder")
                    or self.work.due(kind="dialogue_reminder"))) is not None):
            return await self._step_work(reminder, settings)
        if not self._permitted(settings):
            self.last_outcome = "busy" if settings["busy"] else "disabled"
            return False
        # Recover local effects before model I/O, even when the model itself is unavailable.
        if not feature_question and self._dispatch_if_authorized():
            self._notify_commit()
        now = self.clock()
        snapshot = self.store.snapshot()
        if self._discard_stale_self_wakes(snapshot):
            snapshot = self.store.snapshot()
        # Newly delivered user events take priority over scheduled work.
        work = self.work.due() if self.work is not None and not feature_question else None
        wake_ref = None
        if work is not None and work["origin"] == "self" and work["kind"] in SELF_WAKE_KINDS:
            wake_ref = self._stage_self_wake(work)
            if self.store.reviewed_event(wake_ref):
                self.work.consume_self_wake(work)
                self.last_outcome = "quiet"
                return True
            snapshot = self.store.snapshot()
        elif work is not None and (snapshot.wake_paused or snapshot.cursor <= snapshot.consumed_cursor):
            return await self._step_work(work, settings)
        if not feature_question and wake_ref is None and snapshot.wake_paused and not any(
                event.id in snapshot.pending_events and (event.kind == "dialogue.delivered" or
                (event.producer == "research.public" and event.source_id.startswith("scheduled:")))
                for event in snapshot.events):
            self.last_outcome = "waiting"
            return False
        if not feature_question and wake_ref is None and snapshot.next_wake > now and snapshot.cursor <= snapshot.consumed_cursor:
            self.last_outcome = "waiting"
            return False
        capabilities = self.self_capabilities()
        interval = 0 if feature_question else self.min_interval
        tools = research_tools() if self.active and not feature_question else ()
        wake_timeout = self.timeout * (MAX_RESEARCH_STEPS + 1 if tools else 1)
        batch = self.budget.reserve(self.owner, settings["daily_llm_budget"], interval,
                                    lease_seconds=wake_timeout + 5., require_signals=False)
        if batch is None:
            self.last_outcome = "budget_or_backoff"
            return False
        epoch = self._epoch
        success = False
        try:
            context = build_context(snapshot, now, self.budget.presentation_context(self.owner), feature_question=feature_question)
            context.request["self_capabilities"] = capabilities if feature_question else general_conditions(capabilities)
            if not feature_question:
                sbx_ctx = self._sandbox_workspace_context() if wake_ref is None else None
                if sbx_ctx is not None:
                    context.request["sandbox_workspace"] = sbx_ctx
                if self.memory_notes is not None:
                    try:
                        notes_summary = self.memory_notes.snapshot_notes()
                    except Exception:
                        notes_summary = []
                    if notes_summary:
                        context.request["consolidated_memory_notes"] = notes_summary
                if self.work is not None:
                    context.request["self_todos"] = [
                        {
                            "id": row["id"],
                            "kind": row["kind"],
                            "goal": str(row["goal"])[:200],
                            "next_at": row["next_at"],
                            "runs": row["runs"],
                            "checkpoint": str(row["checkpoint"])[:200],
                        }
                        for row in self.work.list(origin="self", status="active")[:8]
                    ]
            # A non-remembered inspection may inform one local utterance. Never commit a thought,
            # effect or transcript inferred from that view. Pending journal input gets serviced first.
            renderer = self.renderer
            view = None
            if (self.active and renderer and not feature_question and not settings["remember_screen_activity"]
                    and not snapshot.pending_events and not self.store.speech_note()):
                view = renderer.live_speech_observation()
            if view:
                _, (_, kind, appearance) = view
                context.refs["live"] = "temporary-inspection"
                context.request["recent_inputs"].append("live")
                context.request["sources"].append({"id": "live", "speaker": "perception",
                    "evidence_type": "live_observation", "kind": kind, "appearance": appearance,
                    "text": "今の共有範囲で確認した分類。内容や相手の意図は不明。"})
            self._provider_job = asyncio.create_task(self._deliberate(context, () if view else tools, epoch))
            async with asyncio.timeout(wake_timeout) as deadline:
                raw = await self._provider_job
            if deadline.expired():
                raise TimeoutError
            authorized = self.active if feature_question else self._may_run()
            if not authorized or self._epoch != epoch or not self._permitted():
                success = None
                self.last_outcome = "interrupted"
                return False
            if self._discard_stale_self_wakes(context.snapshot):
                self.last_outcome = "stale"
                return False
            heard = {ref for event in snapshot.events if event.producer == "mind.renderer"
                     and event.kind == "speech.result" and event.text == "speak: completed"
                     and now - 86400 <= event.at <= now for ref in event.links}
            recent_spoken = [note.utterance or note.text for note in snapshot.notes if note.id in heard]
            proposal = read_proposal(raw, context, recent_notes=snapshot.notes, recent_spoken=recent_spoken)
            success = True
            if view:
                if (self.renderer is not renderer or self.store.current_version() != snapshot.version
                        or not renderer.finish_live_observation(view, proposal.note, snapshot.version)):
                    self.last_outcome = "stale"
                    return False
                self.last_outcome = "live_observation"
                return True
            if feature_question:
                if not proposal.note or not proposal.note.feature_preference:
                    self.last_outcome = "undecided"
                    return False
                key = proposal.note.feature_preference.capability
                if key.startswith(("body.", "screen.", "voice.")) and self.self_capabilities().get(key) != capabilities[key]:
                    self.last_outcome = "stale"
                    return False
                committed = self.store.remember_requested_preference(context.snapshot, proposal)
            else:
                committed = self.store.commit(context.snapshot, proposal)
            if not committed:
                self.last_outcome = "stale"
                return False
            if wake_ref is not None and self.store.reviewed_event(wake_ref):
                checkpoint = proposal.note.text if proposal.note and wake_ref in proposal.note.links else None
                self.work.consume_self_wake(work, checkpoint)
            if not feature_question:
                self._dispatch_if_authorized()
                if self.proactive is not None and proposal.note is not None and proposal.note.utterance:
                    self._stage_proactive_thought(context.snapshot, proposal.note)
                if proposal.scheduled_task is not None and self.work is not None:
                    self._apply_scheduled_task(proposal.scheduled_task)
                if proposal.sandbox_command is not None and "sandbox_workspace" in context.request:
                    await self._execute_background_sandbox(proposal.sandbox_command)
            self._notify_commit()
            self.last_outcome = (
                "sandbox_proposed" if proposal.sandbox_command is not None
                else ("note" if proposal.note else "quiet")
            )
            return True
        except asyncio.CancelledError:
            self.last_outcome = "interrupted"
            # Foreground cancelled the child call. Cancellation of step()/shutdown must propagate.
            if asyncio.current_task().cancelling():
                success = None
                raise
            if self._epoch != epoch:
                success = None
            return False
        except Exception as exc:
            self.last_outcome = "unavailable"
            LOG.warning("Character inference deferred (%s: %s)", type(exc).__name__, exc)
            return False
        finally:
            self._provider_job = None
            self.budget.settle(self.owner, batch, success=success, retry_delay=self.retry_delay)

    async def _step_work(self, work, settings):
        kind = work.get("kind")
        if kind in {"reminder", "dialogue_reminder"}:
            committed = self.work.commit(work, WorkResult(
                checkpoint=work["goal"], disposition="review"))
            self.last_outcome = "scheduled_work" if committed else "stale"
            if committed:
                self._notify_commit()
            return committed
        if kind in {"dialogue_web", "dialogue_weather"}:
            return await self._step_public_work(work)
        batch = self.budget.reserve(self.owner, settings["daily_llm_budget"], self.min_interval,
                                    lease_seconds=self.timeout + 5., require_signals=False)
        if batch is None:
            self.last_outcome = "budget_or_backoff"
            return False
        epoch, success = self._epoch, False
        try:
            evidence = WorkEvidence(self.work.path, clock=self.clock).context(work["id"])
            # Model-maintained scheduled text tasks have no command or tool
            # dispatch authority; legacy owner work retains its existing path.
            sbx_ctx = (None if kind in DIALOGUE_TASK_KINDS.values()
                       else self._sandbox_workspace_context())
            work = dict(work, evidence=evidence, **({"sandbox_workspace": sbx_ctx} if sbx_ctx is not None else {}))
            if work.get("origin") == "self":
                work["character_background"] = self._character_background
            self._provider_job = asyncio.create_task(self.work_provider(work))
            async with asyncio.timeout(self.timeout) as deadline:
                result = await self._provider_job
            if deadline.expired():
                raise TimeoutError
            if not self._may_run() or not self._permitted() or self._epoch != epoch:
                success = None
                self.last_outcome = "interrupted"
                return False
            if kind in DIALOGUE_TASK_KINDS.values():
                result = WorkResult.model_validate(result).model_copy(update={"sandbox_command": None})
            committed = self.work.commit(work, result)
            success = True
            self.last_outcome = "scheduled_work" if committed else "stale"
            if committed:
                if getattr(result, "sandbox_command", None) is not None:
                    await self._execute_background_sandbox(result.sandbox_command)
                self._notify_commit()
            return committed
        except asyncio.CancelledError:
            success = None
            self.last_outcome = "interrupted"
            if asyncio.current_task().cancelling():
                raise
            return False
        except Exception as exc:
            self.last_outcome = "unavailable"
            LOG.warning("Scheduled text work deferred (%s)", type(exc).__name__)
            return False
        finally:
            self._provider_job = None
            self.budget.settle(self.owner, batch, success=success, retry_delay=self.retry_delay)

    async def _step_public_work(self, work):
        """Execute one fixed, read-only public lookup, without a model tool loop."""
        epoch = self._epoch

        async def lookup():
            if work["kind"] == "dialogue_weather":
                from services.core.chatbot.environment_status import weather
                if os.getenv("ANGELA_WEATHER_ENABLED") != "1":
                    return "Weather lookup is disabled."
                return await weather(work["goal"])
            from services.core.chatbot.web_search import search_web
            rows = await search_web(work["goal"])
            if not rows:
                return "No public search results were available."
            return "Public search excerpts (unverified):\n" + "\n\n".join(
                f"{row.title}\n{row.excerpt}\nSource: {row.url}" for row in rows[:5])

        try:
            self._provider_job = asyncio.create_task(lookup())
            async with asyncio.timeout(self.timeout):
                result = await self._provider_job
        except asyncio.CancelledError:
            self.last_outcome = "interrupted"
            if asyncio.current_task().cancelling():
                raise
            return False
        except Exception:
            result = "Public lookup unavailable during this scheduled run."
        finally:
            self._provider_job = None
        if not self._may_run() or not self._permitted() or self._epoch != epoch:
            self.last_outcome = "interrupted"
            return False
        committed = self.work.commit(work, WorkResult(checkpoint=result[:4000], disposition="review"))
        self.last_outcome = "scheduled_work" if committed else "stale"
        if committed:
            if work.get("origin") == "self":
                self.store.append_event("research.public", f"scheduled:{work['id']}:{work['runs'] + 1}",
                                        "research.receipt", result[:4000], audience="shareable")
            self._notify_commit()
        return committed

    async def _run(self):
        # Bounded polling also sees settings and handoffs written by another local process. Foreground
        # speech and board edits notify immediately. Missed offline time causes only a single wake.
        while not self._closed:
            self._changed.clear()
            try:
                await self.step()
                delay = 60.
                if self.last_outcome in {"note", "quiet", "waiting", "scheduled_work"}:
                    snapshot = self.store.snapshot()
                    if not snapshot.wake_paused:
                        delay = max(1., min(delay, snapshot.next_wake - self.clock()))
                    due_at = self.work.next_at() if self.work is not None else None
                    if due_at is not None:
                        delay = max(1., min(delay, due_at - self.clock()))
                await asyncio.wait_for(self._changed.wait(), delay)
            except TimeoutError:
                pass
            except Exception as exc:
                LOG.warning("Character scheduler deferred (%s)", type(exc).__name__)
                await asyncio.sleep(5.)

    async def close(self):
        self._closed = True
        self._epoch += 1
        if self._provider_job:
            self._provider_job.cancel()
        if self._worker:
            self._worker.cancel()
        jobs = [job for job in (self._worker, self._provider_job) if job is not None]
        try:
            await asyncio.gather(*jobs, return_exceptions=True)
        finally:
            self._listeners.clear()
            if self._writer:
                self._canonical.release_writer()
                self._writer = False
