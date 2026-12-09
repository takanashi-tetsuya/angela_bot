"""Coordinate model generation, memory retrieval and delivery-bound plugin effects."""
from __future__ import annotations

from functools import partial
from time import perf_counter
from typing import Any, Awaitable, Callable

from services.core.chatbot.call_options import accepts_keyword
from services.core.chatbot.character_life import private_desktop
from services.core.chatbot.commit import commit_turn
from services.core.chatbot.conversation import ConversationJournal, ConversationSessionBuffer
from services.core.chatbot.final_answer_gate import FinalAnswerGate
from services.core.chatbot.memory_guard import PrivateMemoryResponseGuard
from services.core.chatbot.prompts import creative_memory_context, route_prompt_addendum
from services.core.chatbot.reply import ChatReply
from services.core.chatbot.request_planning import ChatRequestPlanner, fallback_retrieval_question
from services.core.chatbot.retrieval import prepare_turn
from services.core.chatbot.review import review_reply
from services.core.chatbot.role_guidance import plan_reaction, relationship_dialogue_sources
from services.core.chatbot.trace.live import protect_character_request
from services.core.chatbot.turn import IncomingTurn
from services.core.chatbot.web_answer import WebEvidence
from services.core.chatbot.web_terms import TurnNeeds
from services.core.chatbot.writer import generate_reply, prepare_writer
from packages.protocol.contracts.identity import PlatformIdentity
from packages.protocol.contracts.memory import MemoryPlugin, MemoryRoute, RetrievedMemory, route_memory_query, uses_source_ledger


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

class ConversationCoordinator:
    """One message lifecycle independent of Telegram and storage internals."""

    def __init__(
        self,
        *,
        chat_engine: Any,
        fast_chat_engine: Any | None = None,
        voice_chat_engine: Any | None = None,
        memory_system: MemoryPlugin,
        system_prompt_factory: Callable[[str], str],
        persona_prompt_factory: Callable[[], str] | None = None,
        speaking_persona_factory: Callable[[], str] | None = None,
        persona_fallback_address_factory: Callable[[], str] | None = None,
        sessions: ConversationSessionBuffer,
        private_memory_guard: PrivateMemoryResponseGuard | None = None,
        final_answer_gate: FinalAnswerGate | None = None,
        journal: ConversationJournal | None = None,
        request_planner: ChatRequestPlanner | None = None,
        generation_options_factory: Callable[[PlatformIdentity], dict[str, Any]]
        | None = None,
        social_reasoner: Any | None = None,
        role_state_store: Any | None = None,
    ):
        self.chat_engine = chat_engine
        self.fast_chat_engine = fast_chat_engine
        self.voice_chat_engine = voice_chat_engine
        self.memory_system = memory_system
        self.system_prompt_factory = system_prompt_factory
        self.persona_prompt_factory = persona_prompt_factory
        self.speaking_persona_factory = speaking_persona_factory
        self.persona_fallback_address_factory = persona_fallback_address_factory
        self.sessions = sessions
        self.private_memory_guard = private_memory_guard
        self.final_answer_gate = final_answer_gate
        self.journal = journal
        self.request_planner = request_planner or ChatRequestPlanner(sessions=sessions)
        self.generation_options_factory = generation_options_factory
        self.social_reasoner = social_reasoner
        self.role_state_store = role_state_store
        self._memory_receipts = {}
        self._context_summaries = {}

    @staticmethod
    def route(text: str) -> MemoryRoute:
        return route_memory_query(text)

    def _retrieval_question(
        self,
        identity: PlatformIdentity,
        text: str,
        route: MemoryRoute | None = None,
        *,
        conversation_key: str | None = None,
    ) -> str:
        session = self.sessions.get_for(identity, conversation_key or identity.key)
        return fallback_retrieval_question(session, text, route)

    @staticmethod
    def _route_prompt_addendum(route: MemoryRoute) -> str:
        return route_prompt_addendum(
            creative=route.creative,
            intensity=route.intensity,
        )

    @staticmethod
    def _creative_memory_context(
        memory: RetrievedMemory,
        focus_text: str = "",
    ) -> str:
        """Expose private events and lore vocabulary, not old plot events.

        A historical Episode is valid evidence for a factual question, but it
        is a dangerous template for “who messaged me just now?”.  Creative
        turns therefore receive current/private evidence verbatim while the
        shared story domain contributes only Concept names and descriptions.
        """

        return creative_memory_context(memory.raw_result, focus_text)


    def _persona_fallback_reply(self, text: str) -> str:
        """Localize reserved notices before they enter review and delivery."""
        from services.core.chatbot.persona import get_reply_language
        from services.core.chatbot.reply_notices import localize_notice

        text = localize_notice(text, get_reply_language())
        if self.persona_fallback_address_factory is None:
            return text
        address = self.persona_fallback_address_factory().strip()
        if not address or text.startswith(address + "，"):
            return text
        return address + "，" + text

    @staticmethod
    def _prefer_fast_writer(route: MemoryRoute, *, cached_recall: bool,
                            deep_escalated: bool) -> bool:
        """An unresolved or deep-repaired factual query needs a full answer budget."""

        return not deep_escalated and bool(
            route.intensity == "light"
            or (route.intensity == "standard" and cached_recall)
        )


    async def handle(
        self,
        *,
        identity: PlatformIdentity,
        text: str,
        conversation_key: str | None = None,
        defer_commit: bool = False,
        allowed_scopes: tuple[str, ...] | None = None,
        knowledge_bases: tuple[str, ...] | None = None,
        source_user_text: str | None = None,
        public_group_context: str = "",
        web_evidence: WebEvidence | None = None,
        mentioned_web_lookup: Awaitable[WebEvidence | None] | None = None,
        turn_needs: TurnNeeds | None = None,
        voice_turn: bool = False,
        character_life=None,
        native_public_tool: bool = False,
    ) -> ChatReply:
        started = perf_counter()
        request = IncomingTurn(
            identity=identity, text=text.strip(),
            source_text=(text if source_user_text is None else source_user_text).strip(),
            session_key=conversation_key or identity.key,
            allowed_scopes=allowed_scopes, knowledge_bases=knowledge_bases,
            public_group_context=public_group_context, web=web_evidence,
            mentioned_web=mentioned_web_lookup, needs=turn_needs, voice_turn=voice_turn, character_life=character_life,
            native_public_tool=native_public_tool,
        )
        turn = await prepare_turn(self, request)
        role = await plan_reaction(self, turn)
        writing_started = perf_counter()
        writer = await prepare_writer(self, turn, role)
        with protect_character_request(writer.includes_character_notes):
            draft, metadata = await generate_reply(self, turn, writer, role)
            turn.timings["chat_generation_seconds"] = round(
                perf_counter() - writing_started - turn.timings["web_lookup_wait_seconds"], 6)
            reviewed = await review_reply(self, turn, writer, draft, metadata)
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
            if (private_desktop(identity, request.session_key)
                    and uses_source_ledger(self.memory_system)
                    and accepts_keyword(role.plan.propose_relationship, "dialogue_sources")):
                options["dialogue_sources"] = relationship_dialogue_sources(turn)
            proposal = role.plan.propose_relationship(
                self.role_state_store, role.snapshot, user_text=request.source_text, reply_text=reviewed.text, **options)
        timings = {
            **turn.timings,
            "total_seconds": round(perf_counter() - started, 6),
            "postprocess_seconds": 0.0,
            "deadline_remaining_seconds": None,
        }
        result = ChatReply(
            text=reviewed.text, route=turn.plan.route, memory=turn.memory,
            memory_guard=reviewed.guard, memory_consolidation=reviewed.consolidation,
            generation_metadata=metadata, role_state_proposal=proposal,
            delivery_id=turn.delivery_id, memory_recorded_at=turn.recorded_at,
            dialog_clarification_of=turn.clarification_of, timings=timings,
        )
        result._finalizer = partial(commit_turn, self, turn, result, started, delivered=defer_commit)
        if not defer_commit:
            await result.finalize()
        return result

    def clear_recent_context(
        self,
        identity: PlatformIdentity,
        *,
        conversation_key: str | None = None,
    ) -> int:
        session = conversation_key or identity.key
        from services.core.chatbot.memory_receipt import clear_receipt
        if self.sessions._allows(identity, session):
            clear_receipt(self, identity, session)
            from services.core.chatbot.context_compaction import invalidate
            invalidate(self, identity, session)
        return self.sessions.clear(session, identity=identity)
