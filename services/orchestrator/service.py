"""Run the scheduler independently of chat clients and their model lifetimes."""
import asyncio
import fcntl
import json
import logging
from pathlib import Path
import signal
import sqlite3
import sys

from packages.protocol.contracts.paths import application_home
from services.autonomy.store import AutonomyStore
from services.proactive.research_notes import ResearchNotes
from services.proactive.memory_delivery import MemoryDelivery
from .control import Control
from .dispatcher import Dispatcher
from .ipc import (OWNER, REQUEST_LIMIT, RESPONSE_LIMIT, check_peer, data_directory, frame,
                  private_directory, socket_path)
from .scheduler import Scheduler
from .task_manager import TaskManager

log = logging.getLogger(__name__)


def unit_text():
    template = Path(__file__).with_name("angela-agent.service.in").read_text()
    def quoted(value):
        return '"' + str(value).translate(str.maketrans({"\\":"\\\\", '"':'\\"', "%":"%%",
                                                       "\n":"\\n", "\r":"\\r", "\t":"\\t"})) + '"'
    return template.replace("@PYTHON@", quoted(sys.executable).replace("$","$$")).replace(
        "@HOME_ARG@", quoted("ANGELA_HOME=" + str(application_home())))


async def serve(*, concurrency=3):
    directory = data_directory()
    private_directory(directory)
    path = socket_path()
    private_directory(path.parent)
    with (directory / "service.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("The scheduler for this application home is already running") from None
        store = TaskManager(directory / "tasks.sqlite")
        notes = ResearchNotes(directory / "notes.sqlite")
        dispatcher = Dispatcher(store, notes)
        scheduler = Scheduler(store, dispatcher, concurrency=concurrency)
        control = Control(store, notes, scheduler, directory)
        store.recover()
        memories = MemoryDelivery(store, notes, OWNER)

        next_sync = 0.0
        desktop = None

        async def maintenance():
            nonlocal next_sync, desktop
            await control.drain_fences()
            await memories.flush()
            loop = asyncio.get_running_loop()
            if loop.time() >= next_sync:
                next_sync = loop.time() + 15
                try:
                    if desktop is None:
                        desktop = await asyncio.to_thread(AutonomyStore, directory.parent / "autonomy" / "state.sqlite")
                    await asyncio.to_thread(desktop.sync_tasks, OWNER, notes)
                except (OSError, ValueError, sqlite3.Error) as exc:
                    # Leave the receipt cursor in place for the next attempt.
                    log.warning("Desktop task reflection deferred (%s)", type(exc).__name__)

        scheduler.maintenance = maintenance
        stopped = asyncio.Event()
        connections = set()

        async def client(reader, writer):
            job = asyncio.current_task()
            connections.add(job)
            try:
                check_peer(writer)
                async with asyncio.timeout(5):
                    line = await reader.readuntil(b"\n")
                msg = json.loads(line)
                if not isinstance(msg, dict) or msg.keys() != {"op","args"}:
                    raise ValueError("Invalid control frame")
                result = await control.handle(msg["op"], msg["args"])
                response = frame({"result": result}, RESPONSE_LIMIT)
            except (OSError, KeyError, TypeError, OverflowError, ValueError, asyncio.IncompleteReadError,
                    RecursionError, asyncio.LimitOverrunError) as exc:
                message = str(exc)[:350] if type(exc) is ValueError else "Invalid or unavailable agent operation"
                response = frame({"error": message}, RESPONSE_LIMIT)
            except Exception as exc:
                log.error("Control request failed (%s)", type(exc).__name__)
                response = frame({"error": "Autonomous agent operation failed"}, RESPONSE_LIMIT)
            finally:
                try:
                    if not job.cancelling():
                        writer.write(response)
                        await asyncio.wait_for(writer.drain(), 5)
                except (OSError, TimeoutError):
                    pass
                finally:
                    writer.close()
                    connections.discard(job)

        path.unlink(missing_ok=True)
        server = await asyncio.start_unix_server(client, path=path, limit=REQUEST_LIMIT)
        path.chmod(0o600)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stopped.set)
        runner = asyncio.create_task(scheduler.run())
        closing = asyncio.create_task(stopped.wait())
        print(f"Angela autonomous agent ready: {path}", flush=True)
        try:
            await asyncio.wait([runner, closing], return_when=asyncio.FIRST_COMPLETED)
            if runner.done():
                runner.result()
        finally:
            server.close()
            await server.wait_closed()
            for job in tuple(connections):
                job.cancel()
            await asyncio.gather(*tuple(connections), return_exceptions=True)
            await scheduler.close()
            await asyncio.gather(runner, return_exceptions=True)
            closing.cancel()
            await asyncio.gather(closing, return_exceptions=True)
            path.unlink(missing_ok=True)
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.remove_signal_handler(sig)
