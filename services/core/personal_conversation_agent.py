"""Conversation Agent lifecycle, independent of transport and without new tool grants.

Existing retrieval, model, review and delivery services are injected through the
coordinator. A reply-ready event is not a delivery or execution receipt.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from functools import partial
from time import perf_counter
from typing import Any

from services.core.chatbot.call_options import accepts_keyword
from services.core.chatbot.character_life import private_desktop
from services.core.chatbot.commit import commit_turn
from services.core.chatbot.memory_receipt import prepare_receipt, receipt_context
from services.core.chatbot.reply import ChatReply
from services.core.chatbot.retrieval import prepare_turn
from services.core.chatbot.review import review_reply
from services.core.chatbot.role_guidance import plan_reaction, relationship_dialogue_sources
from services.core.chatbot.trace.live import protect_character_request
from services.core.chatbot.turn import IncomingTurn
from services.core.chatbot.writer import generate_reply, prepare_writer
from services.core.personal_session_state import observe_generation_phase
from packages.protocol.contracts.memory import uses_source_ledger


_PHASES = ("admitted", "recalled", "prepared", "generated", "reviewed", "reply_ready")


@dataclass(frozen=True, slots=True)
class TurnLifecycle:
    """Metadata-only, ordered stages for one turn; no extra persisted dialogue."""
    phases: tuple[str, ...] = field(default=("admitted",))

    @property
    def events(self) -> list[dict[str, Any]]:
        return [{"sequence": n, "phase": phase} for n, phase in enumerate(self.phases)]

    def advance(self, phase: str) -> "TurnLifecycle":
        if len(self.phases) >= len(_PHASES) or _PHASES[len(self.phases)] != phase:
            raise ValueError("Invalid conversation stage transition")
        return TurnLifecycle(self.phases + (phase,))


def _omit_social_guidance(value: Any, guidance: str) -> Any:
    """Copy audit metadata without persisting disposable mental hypotheses."""
    if isinstance(value, str):
        return value.replace(guidance, "[social planning omitted]")
    if isinstance(value, dict):
        return {key: _omit_social_guidance(item, guidance) for key, item in value.items()}
    if isinstance(value, list):
        return [_omit_social_guidance(item, guidance) for item in value]
    if isinstance(value, tuple):
        return tuple(_omit_social_guidance(item, guidance) for item in value)
    return value

class PersonalConversationAgent:
    """Single owner of an admitted conversational turn, not a mutable model object."""

    @staticmethod
    def _advance(lifecycle: TurnLifecycle, phase: str) -> TurnLifecycle:
        updated = lifecycle.advance(phase)
        observe_generation_phase(phase)
        return updated

    async def run(self, host, request: IncomingTurn, *, defer_commit: bool, started: float) -> ChatReply:
        lifecycle = TurnLifecycle()
        memory_context = receipt_context(host, request)
        turn = await prepare_turn(host, request)
        lifecycle = self._advance(lifecycle, "recalled")
        role = await plan_reaction(host, turn)
        writing_started = perf_counter()
        writer = await prepare_writer(host, turn, role)
        lifecycle = self._advance(lifecycle, "prepared")
        with protect_character_request(writer.includes_character_notes):
            draft, metadata = await generate_reply(host, turn, writer, role)
            lifecycle = self._advance(lifecycle, "generated")
            turn.timings["chat_generation_seconds"] = round(
                perf_counter() - writing_started - turn.timings["web_lookup_wait_seconds"], 6)
            reviewed = await review_reply(host, turn, writer, draft, metadata)
            lifecycle = self._advance(lifecycle, "reviewed")
        if writer.includes_character_notes:
            for attempt in metadata.get("attempts", ()):
                for key in ("request", "response", "messages", "system_prompt"):
                    attempt.pop(key, None)
        for guidance in (role.current, role.previous):
            if guidance:
                metadata = _omit_social_guidance(metadata, guidance)
        proposal = None
        if (role.snapshot is not None and hasattr(role.plan, "propose_relationship")
                and reviewed.completed_writer_reply and not reviewed.guard.get("emergency_fallback")
                and metadata.get("final_gate_state", "approved") == "approved"):
            options = {}
            if (private_desktop(request.identity, request.session_key)
                    and uses_source_ledger(host.memory_system)
                    and accepts_keyword(role.plan.propose_relationship, "dialogue_sources")):
                options["dialogue_sources"] = relationship_dialogue_sources(turn)
            proposal = role.plan.propose_relationship(
                host.role_state_store, role.snapshot, user_text=request.source_text, reply_text=reviewed.text, **options)
        timings = {
            **turn.timings,
            "total_seconds": round(perf_counter() - started, 6),
            "postprocess_seconds": 0.0,
            "deadline_remaining_seconds": None,
        }
        lifecycle = self._advance(lifecycle, "reply_ready")
        metadata["agent_turn_events"] = lifecycle.events
        result = ChatReply(
            text=reviewed.text, route=turn.plan.route, memory=turn.memory,
            memory_guard=reviewed.guard, memory_consolidation=reviewed.consolidation,
            generation_metadata=metadata, role_state_proposal=proposal,
            delivery_id=turn.delivery_id, memory_recorded_at=turn.recorded_at,
            user_recorded_at=turn.messages[-1].history_timestamp,
            dialog_clarification_of=turn.clarification_of, timings=timings,
        )
        result.pending_memory_receipt = prepare_receipt(host, turn, result, memory_context)
        result._finalizer = partial(commit_turn, host, turn, result, started, delivered=defer_commit)
        if not defer_commit:
            await result.finalize()
        return result

