"""Coordinate model generation, memory retrieval and delivery-bound plugin effects."""
from __future__ import annotations

from time import perf_counter
from typing import Any, Awaitable, Callable

from services.core.chatbot.conversation import ConversationJournal, ConversationSessionBuffer
from services.core.chatbot.final_answer_gate import FinalAnswerGate
from services.core.chatbot.memory_guard import PrivateMemoryResponseGuard
from services.core.chatbot.prompts import creative_memory_context, route_prompt_addendum
from services.core.chatbot.reply import ChatReply
from services.core.chatbot.request_planning import ChatRequestPlanner, fallback_retrieval_question
from services.core.chatbot.turn import IncomingTurn
from services.core.personal_conversation_agent import PersonalConversationAgent
from services.core.chatbot.web_answer import WebEvidence
from services.core.chatbot.web_terms import TurnNeeds
from packages.protocol.contracts.identity import PlatformIdentity
from packages.protocol.contracts.memory import MemoryPlugin, MemoryRoute, RetrievedMemory, route_memory_query

_DEFAULT_CONTEXT_ENGINE = object()


class ConversationCoordinator:
    """One message lifecycle independent of Telegram and storage internals."""

    def __init__(
        self,
        *,
        chat_engine: Any,
        fast_chat_engine: Any | None = None,
        voice_chat_engine: Any | None = None,
        context_engine: Any = _DEFAULT_CONTEXT_ENGINE,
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
        sandbox_flow: Any | None = None,
        memory_notes: Any | None = None,
    ):
        self.chat_engine = chat_engine
        self.fast_chat_engine = fast_chat_engine
        self.voice_chat_engine = voice_chat_engine
        self.context_engine = chat_engine if context_engine is _DEFAULT_CONTEXT_ENGINE else context_engine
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
        self.sandbox_flow = sandbox_flow
        self.memory_notes = memory_notes
        self.agent = PersonalConversationAgent()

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
        send_interim: Callable[[str, int], Awaitable[str]] | None = None,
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
            send_interim=send_interim,
        )
        return await self.agent.run(self, request, defer_commit=defer_commit, started=started)

    def clear_recent_context(
        self,
        identity: PlatformIdentity,
        *,
        conversation_key: str | None = None,
    ) -> int:
        session = conversation_key or identity.key
        return self.sessions.clear(session, identity=identity)
