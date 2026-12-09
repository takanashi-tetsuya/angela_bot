"""Translate the conversation classifier’s scope into authorized graph queries."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Sequence

from services.core.chatbot.prompts import retrieval_question
from packages.protocol.contracts.memory import DomainRecallRequest
from services.core.chatbot.conversation import ChatTurn, ConversationSessionBuffer
from packages.protocol.contracts.identity import PlatformIdentity
from packages.protocol.contracts.memory import MemoryRoute



def needs_retrieval_history(text: str) -> bool:
    """Fallback-only test for a short, context-dependent utterance."""

    normalized = " ".join(text.split())
    if len(normalized) <= 8:
        return True
    if len(normalized) > 36:
        return False
    return normalized.casefold().startswith(
        (
            "他",
            "她",
            "它",
            "他们",
            "她们",
            "这个",
            "那个",
            "这件事",
            "那件事",
            "前者",
            "后者",
            "然后",
            "后来呢",
            "还有呢",
            "what about",
            "and then",
            "why did they",
            "why did he",
            "why did she",
        )
    )


def fallback_retrieval_question(
    turns: Sequence[ChatTurn],
    text: str,
    route: MemoryRoute | None = None,
) -> str:
    """Build the conservative query used only without model planning."""

    previous = list(turns)[-4:]
    if route is not None and route.creative:
        previous = [item for item in turns if item.role == "user"][-2:]
    if not previous or not (
        needs_retrieval_history(text)
        or (route is not None and route.creative)
    ):
        return text
    history = "\n".join(f"{item.role}: {item.content}" for item in previous)
    return retrieval_question(history, text)


@dataclass(slots=True, frozen=True)
class PlannedChatRequest:
    route: MemoryRoute
    retrieval_question: str
    domain_requests: dict[str, DomainRecallRequest] = field(default_factory=dict)
    planning_seconds: float = 0.0
    planner: str = "fallback"
    error: str = ""
    raw_plan: dict[str, Any] = field(default_factory=dict)
    # Request-local vector created by a semantic-cache probe.  It is not part
    # of traces or prompts and can be reused by retrieval immediately.
    semantic_vector: Any | None = None

    def trace(self) -> dict[str, Any]:
        return {
            "planner": self.planner,
            "planning_seconds": self.planning_seconds,
            "error": self.error,
            "retrieval_question": self.retrieval_question,
            "domain_queries": {
                domain: request.query
                for domain, request in self.domain_requests.items()
            },
            "raw_plan": self.raw_plan,
        }


class ChatRequestPlanner:
    """Form history-aware queries. The memory plugin authorizes each domain."""

    def __init__(self, *, sessions: ConversationSessionBuffer, supports_documents: bool = True):
        self.sessions = sessions
        self.supports_documents = supports_documents

    async def plan(self, *, identity: PlatformIdentity, current_message: str,
                   conversation_key: str | None = None, memory_scope: str = "both") -> PlannedChatRequest:
        meaningful = bool(current_message.strip())
        if memory_scope not in ("none", "private", "knowledge", "both"):
            raise ValueError("Invalid conversation memory scope")
        domains = []
        private = meaningful and memory_scope in ("private", "both")
        knowledge = meaningful and self.supports_documents and memory_scope in ("knowledge", "both")
        if private:
            domains.append("private")
        if knowledge:
            domains.append("knowledge")
        route = MemoryRoute(user=private, public=False, knowledge=knowledge,
                            reason="authorized_graph_scopes", intensity="standard",
                            knowledge_write_policy="none", creative=False)
        query = fallback_retrieval_question(
            self.sessions.get_for(identity, conversation_key or identity.key), current_message, route)
        return PlannedChatRequest(
            route=route, retrieval_question=query, planner="two_layer_memory",
            domain_requests={domain: DomainRecallRequest(query=query) for domain in domains},
        )
