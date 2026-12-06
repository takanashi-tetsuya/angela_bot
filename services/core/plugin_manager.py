"""Bind local plugins to the application data and model transport."""
from pathlib import Path
from packages.protocol.contracts.memory import MemoryPlugin


def load_memory(project_root: Path, *, character_profile: Path | None = None) -> MemoryPlugin:
    import os

    from packages.plugins.memory.mem0_backend import Mem0Backend
    from services.core.chatbot.deployment import read_deployment

    deployment = read_deployment(project_root)
    directory = project_root / os.getenv("AEVNEMA_DIALOG_DIR", "data/sennmem-dialog")
    return Mem0Backend(directory, os.getenv("AEVNEMA_DIALOG_TIMEZONE", "Asia/Tokyo"),
                       profile=character_profile, embedding=deployment.embedding, libraries=deployment.libraries)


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
