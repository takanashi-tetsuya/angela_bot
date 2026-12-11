"""Construct process-wide services and unwind partially initialized resources."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
import os
from pathlib import Path

from packages.protocol.contracts.memory import MemoryPlugin

from services.core.chatbot.chat_service import ConversationCoordinator
from services.core.chatbot.conversation import ConversationJournal, ConversationSessionBuffer
from services.core.chatbot.delivery import DeliveryLedger
from services.core.chatbot.recent_context import RecentContextStore
from services.core.chatbot.event_dedup import PersistentEventDeduplicator
from services.core.chatbot.llm.engine import EngineFactory
from services.core.chatbot.llm.user_settings import UserModelSettingsStore
from services.core.chatbot.persona import (
    get_dynamic_persona_prompt, get_dynamic_system_prompt, get_persona_fallback_address,
    get_speaking_persona_prompt,
)
from services.core.chatbot.request_planning import ChatRequestPlanner
from services.core.chatbot.sandbox_chat import SandboxChatFlow
from services.core.chatbot.settings import PROJECT_ROOT
from services.core.chatbot.utils.logger import setup_logger
from services.core.chatbot.web_terms import classify_chat_turn

logger = setup_logger(__name__)


def _project_path(env_name: str, default: str) -> Path:
    configured = Path(os.getenv(env_name, default))
    return configured if configured.is_absolute() else PROJECT_ROOT / configured


async def create_runtime(runtime_type, *, memory_factory: Callable[[Path], MemoryPlugin], psychology_factory,
                         character_life=None, engine_factory=None):
    engine_factory = engine_factory or EngineFactory.create
    batch_exchanges = int(os.getenv("MEMORY_CONVERSATION_BATCH_EXCHANGES", "4"))
    batch_chars = int(os.getenv("MEMORY_CONVERSATION_BATCH_CHARS", "3000"))
    working_memory_window = int(os.getenv("WORKING_MEMORY_WINDOW", "512"))
    max_concurrency = int(os.getenv("BOT_MAX_CONCURRENCY", "4"))
    event_ttl = float(os.getenv("ADAPTER_EVENT_TTL_SECONDS", "604800"))
    event_lease = float(os.getenv("ADAPTER_EVENT_LEASE_SECONDS", "900"))
    if max_concurrency < 1:
        raise ValueError("BOT_MAX_CONCURRENCY must be positive")

    memory = memory_factory(PROJECT_ROOT)
    personal_owner = getattr(character_life, "personal_owner", None)
    if personal_owner:
        memory.personal_owner = personal_owner
    backend = memory.backend_name
    logger.info("正在为平台适配器加载 %s 记忆库……", backend)
    event_deduplicator: PersistentEventDeduplicator | None = None
    delivery_ledger: DeliveryLedger | None = None
    psychology = None
    try:
        await memory.initialize()
        journal = ConversationJournal(
            _project_path("CONVERSATION_INBOX_DIR", "data/conversation_inbox"),
            batch_exchanges=batch_exchanges,
            batch_chars=batch_chars,
        )
        model_settings_store = UserModelSettingsStore(
            _project_path(
                "USER_MODEL_SETTINGS_PATH", "data/user_model_settings.json"
            )
        )
        # Working context is independent of background character-life mode.
        recent_store = RecentContextStore(PROJECT_ROOT / "data/recent_context.sqlite",
                                         archive=character_life is not None, max_messages=working_memory_window)
        sessions = ConversationSessionBuffer(working_memory_window, recent_store=recent_store,
                                             personal_owner=personal_owner)
        request_planner = ChatRequestPlanner(
            sessions=sessions, supports_documents=memory.supports_documents,
        )
        chat_engine = engine_factory("chat")
        fast_chat_engine = engine_factory("chat_fast")
        # History preparation has its own configured route, independent of which
        # writer (including its fallback) answers the conversation.
        context_engine = None
        if character_life is not None:
            try:
                context_engine = engine_factory("mind")
            except (OSError, ValueError, RuntimeError):
                logger.warning("Optional context preparation route unavailable")
        role_state_path = _project_path("AEVNEMA_ROLE_STATE_PATH", "data/role_state.sqlite")
        psychology = psychology_factory(fast_chat_engine, role_state_path)
        role_state_store = psychology.store if psychology else None
        sandbox_flow = SandboxChatFlow(home=PROJECT_ROOT)
        if character_life is not None and hasattr(character_life, "attach_sandbox"):
            character_life.attach_sandbox(sandbox_flow)
        from services.core.chatbot.memory_notes import MemoryNotes
        memory_notes = MemoryNotes(
            _project_path("ANGELA_MEMORY_NOTES_PATH", "data/memory_notes.json"),
            personal_owner.telegram_id,
            auto_flush=True,
        ) if personal_owner else None
        if memory_notes is not None and character_life is not None and getattr(character_life, "runtime", None) is not None:
            character_life.runtime.memory_notes = memory_notes
        coordinator = ConversationCoordinator(
            chat_engine=chat_engine,
            voice_chat_engine=fast_chat_engine,
            context_engine=context_engine,
            memory_system=memory,
            system_prompt_factory=get_dynamic_system_prompt,
            persona_prompt_factory=get_dynamic_persona_prompt,
            speaking_persona_factory=get_speaking_persona_prompt,
            persona_fallback_address_factory=get_persona_fallback_address,
            sessions=sessions,
            journal=journal,
            request_planner=request_planner,
            generation_options_factory=model_settings_store.request_options,
            social_reasoner=psychology.reasoner if psychology else None,
            role_state_store=role_state_store,
            sandbox_flow=sandbox_flow,
            memory_notes=memory_notes,
        )
        event_deduplicator = PersistentEventDeduplicator(
            _project_path("ADAPTER_EVENT_DB_PATH", "data/adapter_events.db"),
            ttl_seconds=event_ttl,
            lease_seconds=event_lease,
        )
        delivery_ledger = DeliveryLedger(
            _project_path("ADAPTER_DELIVERY_DB_PATH", "data/adapter_delivery.db")
        )
        runtime = runtime_type(
            memory=memory,
            journal=journal,
            model_settings_store=model_settings_store,
            coordinator=coordinator,
            psychology_plugin=psychology,
            role_state_path=role_state_path,
            vision_engine=engine_factory("vision"),
            semaphore=asyncio.Semaphore(max_concurrency),
            event_deduplicator=event_deduplicator,
            delivery_ledger=delivery_ledger,
            web_term_engine=fast_chat_engine,
            turn_classifier=classify_chat_turn,
            character_life=character_life,
            sandbox_flow=sandbox_flow,
        )
        runtime.outbox.restore_recent_context()
        await runtime.retry_delivery_commits()
        return runtime
    except BaseException:
        if psychology is not None:
            with suppress(Exception):
                psychology.close()
        if delivery_ledger is not None:
            with suppress(Exception):
                delivery_ledger.close()
        if event_deduplicator is not None:
            with suppress(Exception):
                event_deduplicator.close()
        await memory.close()
        raise
