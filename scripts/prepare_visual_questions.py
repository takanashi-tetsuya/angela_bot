"""Prepare the configured voice's neutral visual questions without opening an audio device."""
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from services.autonomy.speech import LINES
from services.voice import desktop_audio, question_audio


async def prepare():
    backend = desktop_audio.synthesis_backend()
    if backend not in question_audio.SAMPLE_RATES:
        raise SystemExit(f"Prepared questions are unavailable for {backend}.")
    for intent, text in LINES.items():
        if not intent.startswith("visual_"):
            continue
        if question_audio.read(text, backend, "neutral") is None:
            target = question_audio.destination(text, backend)
            data = await desktop_audio.synthesize_segment(text, japanese=True, backend=backend, emotion="neutral")
            question_audio.validate_clip(data, backend)
            if backend != desktop_audio.synthesis_backend() or target != question_audio.destination(text, backend):
                raise RuntimeError(f"Voice changed during synthesis: {intent}")
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with TemporaryDirectory(dir=target.parent) as staging:
                output = Path(staging) / "voice.wav"
                output.write_bytes(data)
                output.chmod(0o600)
                output.replace(target)
        print(f"{intent} ready", flush=True)


if __name__ == "__main__":
    asyncio.run(prepare())
