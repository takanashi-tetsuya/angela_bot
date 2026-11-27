"""Local speech services and executable discovery."""

import asyncio
from contextlib import suppress
import shutil
import sys
from pathlib import Path


CAPTURE_RATE = 16000
CAPTURE_WINDOW_BYTES = CAPTURE_RATE * 2 * 30


def find_executable(name: str) -> str:
    """Also find tools installed beside Python when launching outside an active venv."""
    executable = shutil.which(name) or shutil.which(name, path=str(Path(sys.executable).parent))
    if executable is None:
        raise FileNotFoundError(f"Install {name} in PATH or beside the Python executable")
    return executable


async def run_local(command, *, input_data=None, env=None, cwd=None, timeout=45, capture_stdout=False):
    """Run a speech engine and reap it if recording, playback or the session is cancelled."""
    child = await asyncio.create_subprocess_exec(
        *command, stdin=asyncio.subprocess.PIPE if input_data is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE if capture_stdout else asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL, env=env, cwd=cwd,
    )
    try:
        async with asyncio.timeout(timeout):
            stdout, _ = await child.communicate(input_data)
        if child.returncode:
            raise OSError(f"{Path(command[0]).name} exited with status {child.returncode}")
        return stdout
    finally:
        if child.returncode is None:
            with suppress(ProcessLookupError):
                child.kill()
            await child.wait()
