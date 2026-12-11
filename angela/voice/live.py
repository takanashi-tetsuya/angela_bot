"""One spoken utterance from the desktop microphone, with live captions while it is spoken."""
from __future__ import annotations

import asyncio
import base64
import binascii
import struct
from collections import deque
from collections.abc import Awaitable, Callable

from .asr import RATE, WINDOW_BYTES, Recognizer

CHUNK_BYTES = 16 * 1024
MAX_UTTERANCE_BYTES = RATE * 2 * 300     # five minutes
PREVIEW_STEP = RATE * 2                  # new audio between two live captions


def _join(prefix: str, suffix: str) -> str:
    suffix = suffix.strip()
    space = " " if prefix and suffix and prefix[-1].isascii() and suffix[0].isascii() and suffix[0].isalnum() else ""
    return (prefix + space + suffix)[:4096]


def _window_end(pcm: bytearray) -> int:
    """Cut a full 30 s window at its quietest 20 ms in the last two seconds."""
    step = RATE // 50 * 2
    start = WINDOW_BYTES - 2 * RATE * 2

    def energy(offset: int) -> int:
        return sum(abs(v) for (v,) in struct.iter_unpack("<h", pcm[offset:offset + step]))

    return min(range(WINDOW_BYTES - step, start - 1, -step), key=energy) + step


class Utterance:
    """Collects PCM chunks; full windows are recognized as they fill, the rest at the end."""

    def __init__(self, recognizer: Recognizer, language: str,
                 on_caption: Callable[[str], Awaitable[None]] | None = None) -> None:
        self.recognizer, self.language, self.on_caption = recognizer, language, on_caption
        self.buffer = bytearray()
        self.received = 0
        self._windows: deque[bytes] = deque()
        self._prefix = ""
        self._last_caption = ""
        self._previewed_at = 0
        self._commit: asyncio.Task | None = None
        self._preview: asyncio.Task | None = None

    def append(self, offset: int, data: str) -> None:
        try:
            chunk = base64.b64decode(data, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("invalid audio encoding") from exc
        if (not chunk or len(chunk) % 2 or len(chunk) > CHUNK_BYTES or offset != self.received
                or self.received + len(chunk) > MAX_UTTERANCE_BYTES):
            raise ValueError("invalid audio chunk")
        self.buffer.extend(chunk)
        self.received += len(chunk)
        while len(self.buffer) >= WINDOW_BYTES:
            cut = _window_end(self.buffer)
            self._windows.append(bytes(self.buffer[:cut]))
            del self.buffer[:cut]
            self._previewed_at = 0
        if self._windows and (self._commit is None or self._commit.done()):
            self._commit = asyncio.create_task(self._commit_windows())
        elif (self.on_caption and len(self.buffer) - self._previewed_at >= PREVIEW_STEP
              and (self._preview is None or self._preview.done())):
            self._previewed_at = len(self.buffer)
            self._preview = asyncio.create_task(self._caption(bytes(self.buffer)))

    async def _commit_windows(self) -> None:
        await self._stop_preview()
        while self._windows:
            self._prefix = _join(self._prefix, await self.recognizer.recognize(self._windows.popleft(), self.language))
            await self._publish(self._prefix)

    async def _caption(self, pcm: bytes) -> None:
        try:
            await self._publish(_join(self._prefix, await self.recognizer.recognize(pcm, self.language, preview=True)))
        except (OSError, TimeoutError, ValueError):
            pass   # a missed caption is harmless; the final pass reports errors

    async def _publish(self, text: str) -> None:
        if self.on_caption and text and text != self._last_caption:
            self._last_caption = text
            await self.on_caption(text)

    async def finish(self) -> tuple[str, bool]:
        """Return the transcript and whether the audio held any sound at all."""
        await self._stop_preview()
        if self._commit is not None:
            await self._commit
        tail, self.buffer = bytes(self.buffer), bytearray()
        text = self._prefix
        if tail:
            text = _join(text, await self.recognizer.recognize(tail, self.language))
        audible = any(abs(v) > 64 for (v,) in struct.iter_unpack("<h", tail)) if tail else bool(text)
        return text, audible

    async def _stop_preview(self) -> None:
        if self._preview is not None:
            self._preview.cancel()
            await asyncio.gather(self._preview, return_exceptions=True)
            self._preview = None

    async def close(self) -> None:
        jobs = [job for job in (self._preview, self._commit) if job is not None]
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
