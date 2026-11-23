"""Bind the model transport and data directory to the two application plugins."""
from pathlib import Path

from packages.protocol.contracts.memory import MemoryPlugin

from services.core.chatbot.llm.engine import Message
from services.core.chatbot.llm.progress_stream import streaming_route
from services.core.chatbot.reply_notices import is_known_failure_notice


def load_memory(project_root: Path, *, character_profile: Path | None = None) -> MemoryPlugin:
    if character_profile is not None:
        from packages.plugins.memory.character_library import character_memory

        return character_memory(project_root, character_profile)
    from packages.plugins.memory import create_memory_backend

    return create_memory_backend(project_root)


def load_psychology(chat_engine, state_path: Path):
    from packages.plugins.psychology import create_psychology_plugin, social_reasoning_enabled

    if not social_reasoning_enabled():
        return None
    engine = streaming_route(
        chat_engine.configs, total_timeout=12.0, first_output_timeout=60, idle_timeout=20,
    )
    return create_psychology_plugin(
        engine, state_path=state_path, message_factory=Message, is_failure_notice=is_known_failure_notice,
    )


def task_experience(directory: Path, owner: str):
    """Provide the orchestrator with a separate, owner-scoped SENNMEM experience graph."""
    from packages.plugins.memory.task_experience import TaskExperience

    return TaskExperience(directory, owner)
