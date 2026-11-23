"""Generate speech as PCM WAV bytes using the system's eSpeak NG voices."""

import subprocess
import tempfile
from pathlib import Path

from . import find_executable


def synthesize(text: str, *, voice: str = "cmn") -> bytes:
    if not text.strip() or "\0" in text:
        raise ValueError("Expected nonempty speech text without NUL characters")
    with tempfile.TemporaryDirectory(prefix="angela-tts-") as work:
        wav = Path(work, "speech.wav")
        subprocess.run(
            [find_executable("espeak-ng"), "-b", "1", "-v", voice, "-w", str(wav), "--stdin"],
            input=text.encode("utf-8"), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            check=True, timeout=60,
        )
        return wav.read_bytes()
