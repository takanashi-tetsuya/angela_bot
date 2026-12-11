"""Run a local helper program (speech engine, recognizer, screenshot) as a child that is always reaped."""
from __future__ import annotations

import asyncio
from contextlib import suppress
from pathlib import Path


async def run_process(argv: list[str | Path], *, input_data: bytes | None = None, env: dict[str, str] | None = None,
                      cwd: Path | None = None, timeout: float = 60, capture_stdout: bool = False) -> bytes:
    child = await asyncio.create_subprocess_exec(
        *map(str, argv),
        stdin=asyncio.subprocess.PIPE if input_data is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE if capture_stdout else asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE, env=env, cwd=cwd)
    try:
        async with asyncio.timeout(timeout):
            stdout, stderr = await child.communicate(input_data)
        if child.returncode:
            detail = (stderr or b"").decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
            raise OSError(f"{Path(str(argv[0])).name} exited with status {child.returncode}: {detail[0][:200]}")
        return stdout or b""
    finally:
        if child.returncode is None:
            with suppress(ProcessLookupError):
                child.kill()
            await child.wait()
