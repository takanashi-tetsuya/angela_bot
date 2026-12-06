"""Supervise the configured messaging process alongside a real desktop session."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import sys


@asynccontextmanager
async def configured_bot_session(env, *, command=None):
    """The child owns its own platform storage and its existing single-instance lock.

    Failure of this optional transport is visible but does not terminate the desktop.
    Leaving the desktop also shuts down this child (not any separately launched bot).
    """
    argv = command or [sys.executable, "-m", "services.core.chatbot"]
    try:
        process = await asyncio.create_subprocess_exec(*argv, env=env, start_new_session=True)
    except OSError as error:
        print(f"Angela messaging bot could not start ({type(error).__name__}).", file=sys.stderr, flush=True)
        yield None
        return

    async def report_exit():
        code = await process.wait()
        print(f"Angela messaging bot stopped (exit {code}); desktop remains available.",
              file=sys.stderr, flush=True)

    print("Angela configured messaging bot starting.", file=sys.stderr, flush=True)
    watcher = asyncio.create_task(report_exit())
    try:
        yield process
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
        if process.returncode is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(process.wait(), timeout=20)
            except TimeoutError:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.wait()
