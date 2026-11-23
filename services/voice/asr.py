"""Transcribe a 16 kHz, mono PCM WAV file with a local whisper.cpp model."""

import subprocess
import tempfile
import wave
from pathlib import Path

from . import find_executable


def transcribe(audio: Path, model: Path, *, language: str = "auto") -> str:
    audio = audio.resolve(strict=True)
    model = model.resolve(strict=True)
    with wave.open(str(audio), "rb") as recording:
        if (recording.getnchannels(), recording.getsampwidth(), recording.getframerate()) != (1, 2, 16000):
            raise ValueError("Expected a mono 16-bit PCM WAV recording at 16000 Hz")
    with tempfile.TemporaryDirectory(prefix="angela-asr-") as work:
        output = Path(work, "transcript")
        subprocess.run(
            [find_executable("whisper-cli"), "-m", str(model), "-f", str(audio), "-l", language,
             "-nt", "-otxt", "-of", str(output)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            check=True, timeout=180,
        )
        return output.with_suffix(".txt").read_text(encoding="utf-8").strip()
