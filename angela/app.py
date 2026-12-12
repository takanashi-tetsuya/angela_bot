"""Composition root: builds every part once and runs the chosen surfaces."""
from __future__ import annotations

import asyncio
import logging
import secrets
from contextlib import AsyncExitStack
from dataclasses import dataclass

from angela.config import Config
from angela.conversation.agent import SEND_MESSAGE
from angela.conversation.assistant import Assistant, Services
from angela.conversation.context import ContextManager
from angela.conversation.events import EventStore
from angela.conversation.history import History
from angela.conversation.notifier import Notifier
from angela.infra.db import Database
from angela.infra.slot import InferenceSlot
from angela.llm import LLM
from angela.memory import MemoryService
from angela.memory.notes import NotesStore
from angela.memory.service import Mem0Memory
from angela.memory.writer import MemoryWriter
from angela.mind.psychology import Psychology
from angela.mind.scheduler import Mind
from angela.mind.store import MindStore
from angela.perception import build_screen_reader, screen_tools
from angela.persona.persona import load_persona
from angela.sandbox.approvals import ApprovalStore
from angela.sandbox.guardian import Guardian
from angela.sandbox.podman import PodmanRunner
from angela.sandbox.service import Sandbox, Workspace
from angela.sandbox.tools import sandbox_tools
from angela.tools import ToolRegistry
from angela.tools.knowledge import knowledge_tool
from angela.tools.memory_tools import history_tools, memory_tools, note_tools
from angela.tools.schedule import schedule_tools
from angela.tools.weather import weather_tools
from angela.tools.web import web_tools

log = logging.getLogger(__name__)


@dataclass(slots=True)
class App:
    config: Config
    db: Database
    llm: LLM
    assistant: Assistant
    mind: Mind

    async def close(self) -> None:
        async with AsyncExitStack() as stack:
            stack.callback(self.db.close)
            stack.push_async_callback(self.llm.close)
            stack.push_async_callback(self.assistant.s.memory.close)
            await self.assistant.close()  # flush queued writes before releasing the stores


def build(config: Config, *, memory: MemoryService | None = None, llm: LLM | None = None) -> App:
    db = Database(config.data_dir / "angela.sqlite")
    slot = getattr(llm, "slot", None) or InferenceSlot()
    llm = llm or LLM(config.models, slot=slot, log_requests=config.logging.api_requests)
    memory = memory or Mem0Memory(config)
    store = MindStore(db)
    zone = config.owner.zone
    history = History(db)
    events = EventStore(db)
    notes = NotesStore(db)
    writer = MemoryWriter(db, memory, slot, config.memory)
    tools = ToolRegistry()
    tools.add(SEND_MESSAGE)
    if config.memory.libraries:
        tools.add(knowledge_tool({name: config.path(lib.path) for name, lib in config.memory.libraries.items()}))
    tools.extend(memory_tools(memory, writer))
    tools.extend(note_tools(notes))
    tools.extend(history_tools(history, events, zone))
    tools.extend(schedule_tools(store, zone, config.tools))
    if config.tools.web:
        tools.extend(web_tools())
    if config.tools.weather:
        tools.extend(weather_tools(config.tools.default_location))
    sandbox = None
    if config.sandbox.enabled:
        workspace = config.path(config.sandbox.workspace)
        sandbox = Sandbox(PodmanRunner(config.sandbox, workspace), Guardian(llm, config.sandbox),
                          ApprovalStore(db), Workspace(workspace))
        tools.extend(sandbox_tools(sandbox))
    screen = build_screen_reader(config, llm)
    if screen is not None:
        if problem := screen.problem():
            log.warning("screen perception is on but cannot work: %s", problem)
        tools.extend(screen_tools(screen, store))
    services = Services(config=config, persona=load_persona(config.persona), llm=llm, memory=memory,
                        history=history, mind=store, tools=tools, notifier=Notifier(config.mind.notify_platform),
                        psychology=Psychology(store, history, zone) if config.mind.psychology else None,
                        events=events, context=ContextManager(db, llm, history, events, config.conversation, zone),
                        notes=notes, writer=writer, slot=slot, sandbox=sandbox, screen=screen)
    assistant = Assistant(services)
    return App(config, db, llm, assistant, Mind(assistant))


async def _supervise(name: str, coroutine) -> None:
    """A platform that fails is logged; Angela keeps running on the others."""
    try:
        await coroutine
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("%s stopped", name)


async def serve(app: App, *, console: bool = False, desktop: bool = False) -> int:
    from angela.surfaces.platforms._support import AdapterRuntime
    from angela.surfaces.platforms.registry import starter

    runtime = AdapterRuntime(app.assistant)
    tasks: list[asyncio.Task] = [asyncio.create_task(app.mind.run(), name="mind"),
                                 asyncio.create_task(app.assistant.s.writer.run(), name="memory-writer")]
    for name in app.config.platforms.enabled:
        tasks.append(asyncio.create_task(_supervise(name, starter(name)(runtime)), name=name))
    exit_code = 0
    async with AsyncExitStack() as stack:
        stack.push_async_callback(app.close)
        try:
            if desktop:
                from angela.surfaces.desktop.launcher import run_godot
                from angela.surfaces.desktop.server import DesktopServer
                from angela.voice import build_recognizer
                from angela.voice.engines import desktop_engine

                engine = await stack.enter_async_context(desktop_engine(app.config))
                token = secrets.token_urlsafe(32)
                server = DesktopServer(app.assistant, token, app.config.desktop.host, app.config.desktop.port,
                                       engine=engine, recognizer=build_recognizer(app.config),
                                       wander_minutes=app.config.desktop.wander_minutes)
                port = await server.start()
                stack.push_async_callback(server.close)
                exit_code = await run_godot(app.config, port, token)
            elif console:
                from angela.surfaces.console import run_console

                await run_console(app.assistant)
            else:
                log.info("Angela is running with %s", ", ".join(app.config.platforms.enabled) or "no platforms")
                await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                # Cancelling gather() already cancelled its children. A second cancel
                # would interrupt their cleanup, leaving Telegram's long poll open.
                if not task.cancelling():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    return exit_code
