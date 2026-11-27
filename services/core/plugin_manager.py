"""Bind local plugins to the application data and model transport."""
from pathlib import Path
from typing import TYPE_CHECKING

from packages.protocol.contracts.memory import MemoryPlugin

if TYPE_CHECKING:
    from packages.plugins.voice import StellarVoice


def load_memory(project_root: Path, *, character_profile: Path | None = None) -> MemoryPlugin:
    if character_profile is not None:
        from packages.plugins.memory.character_library import character_memory

        return character_memory(project_root, character_profile)
    from packages.plugins.memory import create_memory_backend

    return create_memory_backend(project_root)


def load_psychology(chat_engine, state_path: Path):
    from packages.plugins.psychology import create_psychology_plugin, social_reasoning_enabled

    from services.core.chatbot.llm.engine import Message
    from services.core.chatbot.llm.progress_stream import streaming_route
    from services.core.chatbot.reply_notices import is_known_failure_notice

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


def existing_relationship_revision(path: Path, identity, persona: str, *, plugin_loaded: bool) -> int:
    from packages.plugins.psychology import RoleStateStore, social_reasoning_enabled

    if plugin_loaded or social_reasoning_enabled():
        return RoleStateStore.existing_revision(path, identity, persona)
    return 0


def forget_inactive_relationship(path: Path, identity, source_id: str, *, known_source: bool) -> None:
    """Honor withdrawal from an existing role store while social planning is disabled."""
    from contextlib import closing
    from packages.plugins.psychology import RoleStateStore

    if path.is_file():
        with closing(RoleStateStore(path)) as store:
            store.forget_source(identity, source_id, known_source=known_source)


def load_voice() -> "StellarVoice":
    """Discover the local voice pack. Weights are opened only for synthesis."""
    from packages.plugins.voice import StellarVoice
    from packages.protocol.contracts.paths import application_home
    from services.voice import run_local
    from services.voice.settings import option

    directory = option("stellar_model_dir", "ANGELA_STELLAR_MODEL_DIR", "local_assets/voice/stellar")
    return StellarVoice((application_home() / Path(directory).expanduser()).resolve(), run_process=run_local)
