"""Bounded Whisper windows for a single continuous microphone utterance."""
from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
import struct

from . import desktop_audio as audio


def _join(prefix: str, suffix: str) -> str:
    suffix = suffix.strip()
    separator = ""
    if prefix and suffix and prefix[-1].isascii() and suffix[0].isascii() and suffix[0].isalnum():
        separator = " "
    text = prefix + separator + suffix
    if len(text) > 4096:
        raise ValueError("Utterance exceeds the desktop transcript limit")
    return text


def _window_end(pcm: bytearray) -> int:
    """Prefer a quiet 20 ms interval near Whisper's 30 s limit when speech spans windows."""
    end = audio.MAX_RECORDING
    interval = audio.RATE // 50 * 2
    start = max(0, end - 2 * audio.RATE * 2)
    if end - start < interval:
        return end

    def energy(offset):
        return sum(abs(value) for value, in struct.iter_unpack("<h", pcm[offset:offset + interval]))

    # Prefer the latest pause when several intervals are completely quiet.
    best = min(range(end - interval, start - 1, -interval), key=energy)
    return best + interval


class LiveTranscription:
    step = audio.RATE * 2  # minimum amount of new PCM between partial hypotheses

    def __init__(self, language: str, publish: Callable[[str], Awaitable[None]]):
        self.language, self.publish = language, publish
        self._windows: deque[bytes] = deque()
        self._commit: asyncio.Task | None = None
        self._preview: asyncio.Task | None = None
        self._version = 0
        self._at = 0
        self._prefix = self._last = ""

    def feed(self, buffer: bytearray) -> None:
        while len(buffer) >= audio.MAX_RECORDING:
            cut = _window_end(buffer)
            self._windows.append(bytes(buffer[:cut]))
            del buffer[:cut]
            self._version += 1
            self._at = 0
        if self._commit is not None:
            if not self._commit.done() or self._commit.exception() is not None:
                return
        if self._windows:
            self._commit = asyncio.create_task(self._commit_windows())
            return
        if len(buffer) - self._at >= self.step and (self._preview is None or self._preview.done()):
            self._at = len(buffer)
            self._preview = asyncio.create_task(self._update(bytes(buffer), self._version))

    async def _commit_windows(self) -> None:
        await self._stop_preview()
        while self._windows:
            text = await audio.recognize(self._windows.popleft(), language=self.language)
            self._prefix = _join(self._prefix, text)
            await self._hypothesis(self._prefix)

    async def _hypothesis(self, text: str) -> None:
        if text and text != self._last:
            self._last = text
            await self.publish(text)

    async def _update(self, pcm: bytes, version: int) -> None:
        try:
            text = await audio.recognize_preview(pcm, language=self.language)
            if version == self._version:
                await self._hypothesis(_join(self._prefix, text))
        except (OSError, TimeoutError, ValueError):
            # A preview can be skipped. The final pass reports recognition errors.
            pass

    async def finish(self, tail: bytes) -> str:
        await self._stop_preview()
        if self._commit is not None:
            await self._commit
        if tail:
            return _join(self._prefix, await audio.recognize(tail, language=self.language))
        return self._prefix

    async def _stop_preview(self) -> None:
        if self._preview is not None:
            self._preview.cancel()
            await asyncio.gather(self._preview, return_exceptions=True)
            self._preview = None

    async def close(self) -> None:
        jobs = [task for task in (self._preview, self._commit) if task is not None]
        for task in jobs:
            task.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        self._windows.clear()
