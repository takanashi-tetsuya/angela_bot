"""Local speech recognition with whisper.cpp's ``whisper-cli``."""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from angela.config import Config
from angela.infra.process import run_process

from .audio import pcm16_wav

RATE = 16000                       # the desktop records mono 16 kHz PCM16
WINDOW_BYTES = RATE * 2 * 30       # whisper's 30 s context
LANGUAGES = ("auto", "ja", "zh", "en")


@dataclass
class Recognizer:
    binary: str
    model: Path
    preview_model: Path | None = None

    def problem(self) -> str | None:
        if shutil.which(self.binary) is None and not Path(self.binary).is_file():
            return f"找不到 {self.binary}"
        if not self.model.is_file():
            return f"找不到 whisper 模型：{self.model}"
        return None

    async def recognize(self, pcm: bytes, language: str = "auto", *, preview: bool = False) -> str:
        if not 0 < len(pcm) <= WINDOW_BYTES or len(pcm) % 2:
            raise ValueError("invalid microphone audio")
        if language not in LANGUAGES:
            raise ValueError("unsupported recognition language")
        if not any(pcm):
            return ""
        model = self.preview_model if preview and self.preview_model and self.preview_model.is_file() else self.model
        # One encoder position covers 20 ms; short utterances need not encode 30 s of padding.
        positions = len(pcm) // (RATE * 2 // 50) + 1
        context = min(1500, max(256 if preview else 1024, positions + 100))
        cores = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
        output = await run_process(
            [self.binary, "-m", model, "-f", "-", "-l", language, "-ng", "-t", str(min(8, cores)),
             "-ac", str(context), "-np", "-nt", "-otxt", "-of", "-"],
            input_data=pcm16_wav(pcm, RATE), capture_stdout=True, timeout=60)
        return output.decode("utf-8", "replace").strip()[:4096]


def build_recognizer(config: Config) -> Recognizer | None:
    voice = config.voice
    if not voice.microphone:
        return None
    preview = config.path(voice.whisper_preview_model) if voice.whisper_preview_model else None
    return Recognizer(voice.whisper_binary, config.path(voice.whisper_model), preview)
