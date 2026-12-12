"""Qwen3-TTS speaker conditioning and the desktop's private, long-lived CPU worker."""
from __future__ import annotations

import asyncio
import logging
import math
import struct
from contextlib import suppress
from pathlib import Path

log = logging.getLogger(__name__)
VECTOR = struct.Struct("<1024f")
STYLES = ("happy", "sad", "angry", "surprised")
ALIASES = {"excited": "happy", "curious": "surprised", "confused": "surprised"}


def vector(path: Path) -> tuple[float, ...]:
    with path.open("rb") as source:
        raw = source.read(VECTOR.size + 1)
    if len(raw) != VECTOR.size:
        raise ValueError(f"Expected 1024 floats in {path.name}")
    values = VECTOR.unpack(raw)
    if not any(values) or not all(map(math.isfinite, values)):
        raise ValueError(f"Invalid speaker vector in {path.name}")
    return values


def valid_vector(path: Path) -> bool:
    try:
        vector(path)
    except (OSError, ValueError):
        return False
    return True


def speaker_vector(folder: Path, emotion: str, intensity: float) -> bytes:
    """Interpolate between the neutral voice and a learned emotion at constant magnitude."""
    if not 0 <= intensity <= 1:
        raise ValueError("Voice intensity must be between 0 and 1")
    base = vector(folder / "base.bin")
    emotion = ALIASES.get(emotion, emotion)
    if not intensity or emotion not in STYLES:
        return VECTOR.pack(*base)
    target = vector(folder / (emotion + ".bin"))
    if intensity == 1:
        return VECTOR.pack(*target)
    mixed = [a + (b - a) * intensity for a, b in zip(base, target, strict=True)]
    length = math.hypot(*mixed)
    if length < 1e-8:
        raise ValueError("Invalid interpolated speaker vector")
    scale = math.hypot(*base) / length
    return VECTOR.pack(*(value * scale for value in mixed))


class QwenWorker:
    """One model per desktop. Requests and PCM never leave the two anonymous pipes."""

    def __init__(self, binary: Path, model: Path, env: dict[str, str]) -> None:
        self.binary, self.model, self.env = binary, model, env
        self.process: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()

    async def start(self) -> asyncio.subprocess.Process:
        if self.process is not None and self.process.returncode is None:
            return self.process
        proc = await asyncio.create_subprocess_exec(
            self.binary, self.model, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, env=self.env, start_new_session=True)
        self.process = proc
        try:
            assert proc.stdout is not None
            if await asyncio.wait_for(proc.stdout.readline(), 90) != b"ready\n":
                raise OSError("Qwen3-TTS failed to load the model")
        except BaseException:
            await self.close()
            raise
        log.info("Qwen3-TTS loaded on CPU (PID %d)", proc.pid)
        return proc

    async def synthesize(self, text: str, speaker: bytes, rate: float) -> bytes:
        data = text.encode()
        async with self._lock:
            proc = await self.start()
            assert proc.stdin is not None and proc.stdout is not None
            try:
                async with asyncio.timeout(300):
                    proc.stdin.write(struct.pack("<IIf", len(data), len(speaker), rate) + data + speaker)
                    await proc.stdin.drain()
                    header = await proc.stdout.readexactly(8)
                    magic, length = struct.unpack("<4sI", header)
                    if magic != b"RIFF" or not 36 < length <= 24000 * 2 * 120 + 36:
                        raise OSError("Invalid Qwen3-TTS audio length")
                    return header + await proc.stdout.readexactly(length)
            except BaseException as exc:
                # Discard an interrupted response before any further utterance.
                await self.close()
                if isinstance(exc, asyncio.IncompleteReadError):
                    raise OSError("Qwen3-TTS stopped during synthesis") from exc
                raise

    async def close(self) -> None:
        proc, self.process = self.process, None
        if proc is None:
            return
        if proc.stdin:
            proc.stdin.close()
        try:
            await asyncio.wait_for(proc.communicate(), 2)
        except TimeoutError:
            with suppress(ProcessLookupError):
                proc.kill()
            await proc.communicate()
        log.info("Qwen3-TTS stopped (PID %d)", proc.pid)
