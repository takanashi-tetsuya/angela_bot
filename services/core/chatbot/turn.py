"""One incoming message and its authorized recall results."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Awaitable, Callable

from services.core.chatbot.character_life import CharacterLife
from services.core.chatbot.conversation import ChatTurn
from services.core.chatbot.request_planning import PlannedChatRequest
from services.core.chatbot.web_answer import WebEvidence
from services.core.chatbot.web_terms import TurnNeeds
from packages.protocol.contracts.identity import PlatformIdentity
from packages.protocol.contracts.memory import RetrievedMemory


@dataclass(frozen=True, slots=True)
class IncomingTurn:
    identity: PlatformIdentity
    text: str
    source_text: str
    session_key: str
    allowed_scopes: tuple[str, ...] | None
    knowledge_bases: tuple[str, ...] | None
    public_group_context: str
    web: WebEvidence | None
    mentioned_web: Awaitable[WebEvidence | None] | None
    needs: TurnNeeds | None
    voice_turn: bool = False
    character_life: CharacterLife | None = None
    native_public_tool: bool = False
    send_interim: Callable[[str, int], Awaitable[str]] | None = None


@dataclass(slots=True)
class RecalledTurn:
    request: IncomingTurn
    plan: PlannedChatRequest
    memory: RetrievedMemory
    messages: list[ChatTurn]
    delivery_id: str
    recorded_at: str | None
    clarification_of: tuple[str, str] | None
    timings: dict[str, float]
    prepared_note_sources: tuple[str, ...] = ()
