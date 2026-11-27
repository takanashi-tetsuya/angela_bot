"""Transcribe files or bounded microphone segments with local whisper.cpp."""

from io import BytesIO
import os
import subprocess
import tempfile
import wave
from pathlib import Path

from packages.protocol.contracts.paths import application_home

from . import CAPTURE_RATE, CAPTURE_WINDOW_BYTES, find_executable, run_local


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


async def recognize_pcm(pcm: bytes, language: str, *, preview: bool) -> str:
    if not 0 < len(pcm) <= CAPTURE_WINDOW_BYTES or len(pcm) % 2:
        raise ValueError("Invalid microphone audio")
    if language not in {"auto", "zh", "ja"}:
        raise ValueError("Unsupported recognition language")
    if not any(pcm):
        return ""
    models_dir = application_home() / "data/models/whisper"
    tiny = models_dir / "ggml-tiny-q5_1.bin"
    model = models_dir / "ggml-small-q5_1.bin"
    if preview and tiny.is_file():
        model = tiny
    elif override := os.getenv("ANGELA_WHISPER_MODEL"):
        model = Path(override)
    elif not model.is_file():
        model = tiny
    if not model.is_file():
        raise FileNotFoundError("Install a multilingual whisper.cpp model")
    wav = BytesIO()
    with wave.open(wav, "wb") as stream:
        stream.setparams((1, 2, CAPTURE_RATE, 0, "NONE", ""))
        stream.writeframes(pcm)
    # Whisper's encoder takes one context position per 20 ms. Small utterances
    # need not encode 30 s of padded silence. Preserve more context on the
    # final pass for soft consonants, and keep the full window for long turns.
    frame_bytes = CAPTURE_RATE * 2 // 50
    positions = (len(pcm) + frame_bytes - 1) // frame_bytes
    audio_context = min(1500, max(256 if preview else 1024, positions + 100))
    cores = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
    output = await run_local([find_executable("whisper-cli"), "-m", model, "-f", "-", "-l", language,
                              "-ng", "-t", str(min(8, cores)), "-ac", str(audio_context),
                              "-np", "-nt", "-otxt", "-of", "-"],
                             input_data=wav.getvalue(), capture_stdout=True, timeout=60)
    return output.decode("utf-8").strip()[:4096]
