"""Generate 24 kHz mono speech with the native Qwen3-TTS CustomVoice CLI."""

from __future__ import annotations

from io import BytesIO
from math import isfinite
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import wave

from packages.protocol.contracts.paths import application_home

from . import run_local
from .settings import option


SPEAKER = "ono_anna"
LANGUAGES = {"ja": "Japanese", "zh": "Chinese", "en": "English"}
# The 0.6B engine selects a per-speaker emotion embedding. For this preset
# --emotion-strength has no effect. Intensity also scales a small tempo change.
# Each tuple contains the upstream emotion and the tempo offset at full strength.
STYLES: dict[str, tuple[str | None, float]] = {
    "neutral": (None, 0.0),
    "happy": ("joy", 0.08),
    "sad": ("sad", -0.10),
    "angry": ("anger", 0.06),
    "surprised": ("surprise", 0.08),
    "curious": ("surprise", -0.02),
    "confused": ("surprise", -0.07),
    "relaxed": (None, -0.08),
    "fear": ("fear", 0.04),
    "disgust": ("disgust", -0.04),
}
MODEL_FILES = ("config.json", "model.safetensors", "vocab.json", "merges.txt",
               "speech_tokenizer/config.json", "speech_tokenizer/model.safetensors")
EMOTION_FILES = ("ang", "disgust", "fear", "joy", "sad", "surprise")
MAX_SECONDS = 120


def _paths() -> tuple[Path, Path, Path]:
    root = application_home() / ".cache/voice/qwen3-tts"
    binary = Path(os.getenv("ANGELA_QWEN_BIN") or root / "qwen_tts").expanduser().resolve()
    assets = Path(os.getenv("ANGELA_QWEN_ASSETS_DIR") or binary.parent).expanduser().resolve()
    model = Path(os.getenv("ANGELA_QWEN_MODEL") or root / "qwen3-tts-0.6b").expanduser().resolve()
    return binary, assets, model


def _check_installation(binary: Path, assets: Path, model: Path, emotion_files: tuple[str, ...]) -> None:
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise FileNotFoundError("Missing Qwen3-TTS executable (ANGELA_QWEN_BIN)")
    for name in MODEL_FILES:
        path = model / name
        if not path.is_file() or path.stat().st_size == 0:
            raise FileNotFoundError(f"Missing Qwen3-TTS CustomVoice file {name} (ANGELA_QWEN_MODEL)")
        # aria2 preallocates the final pathname and size while chunks are still missing.
        if path.with_suffix(path.suffix + ".aria2").exists():
            raise OSError(f"Qwen3-TTS model download is incomplete: {name}")
    for token in emotion_files:
        name = f"presets/emovoice/{SPEAKER}_{token}.bin"
        path = assets / name
        if not path.is_file() or path.stat().st_size != 1024 * 4:
            raise FileNotFoundError(f"Missing Qwen3-TTS emotion asset {name} (ANGELA_QWEN_ASSETS_DIR)")


def assets_ready() -> bool:
    """Return whether the base engine, speech decoder and female voice assets are installed."""
    try:
        _check_installation(*_paths(), EMOTION_FILES)
    except OSError:
        return False
    return True


async def synthesize(text: str, *, language: str, emotion: str = "neutral",
                     intensity: float = 0.75, seed: int | None = None) -> bytes:
    """Synthesize one segment. Chat text is literal and never enables CLI emotion markup."""
    if not isinstance(text, str) or not text.strip() or "\0" in text or len(text) > 1200:
        raise ValueError("Expected a nonempty speech segment of at most 1200 characters")
    if language not in LANGUAGES:
        raise ValueError("Unsupported Qwen3-TTS language")
    if emotion not in STYLES:
        raise ValueError("Unsupported Qwen3-TTS emotion")
    if type(intensity) not in (float, int) or not isfinite(intensity) or not 0 <= intensity <= 1:
        raise ValueError("Speech emotion intensity must be between 0 and 1")
    if seed is not None and (type(seed) is not int or not 0 <= seed <= 2**31 - 1):
        raise ValueError("Speech seed must be a nonnegative 32-bit signed integer")
    device = option("qwen_device", "ANGELA_QWEN_DEVICE", "cpu").lower()
    if device not in {"cpu", "cuda"}:
        raise ValueError("ANGELA_QWEN_DEVICE must be cpu or cuda")
    binary, assets, model = _paths()
    style, tempo = STYLES[emotion]
    token = "ang" if style == "anger" else style
    _check_installation(binary, assets, model, (token,) if token and intensity else ())
    with TemporaryDirectory(prefix="angela-qwen-") as folder:
        wav = Path(folder, "speech.wav")
        command = [binary, "-d", model, "-s", SPEAKER, "-l", LANGUAGES[language], "--backend", device,
                   "--no-compose", "--silent", "--max-duration", str(MAX_SECONDS),
                   "--text", text, "-o", wav]
        if intensity and style:
            command.extend(["--emotion", style])
        if intensity and tempo:
            command.extend(["--rate", f"{1.0 + tempo * intensity:.3f}"])
        if seed is not None:
            command.extend(["--seed", str(seed)])
        # The fused INT8 CUDA path corrupted speech on the 0.6B/RTX 4070 pair.
        # CUDA's standard offload uses BF16. Keep experimental switches local to
        # upstream benchmarks, even if the desktop inherits their environment.
        env = {key: value for key, value in os.environ.items() if not key.startswith("QWEN_CUDA_")}
        if device == "cpu":
            command.append("--int8")
        # The native engine resolves its bundled presets relative to its cwd.
        await run_local(command, cwd=assets, env=env, timeout=300)
        if not wav.is_file() or wav.stat().st_size > 24000 * 2 * MAX_SECONDS + 4096:
            raise OSError("Qwen3-TTS did not produce a bounded WAV segment")
        data = wav.read_bytes()
    try:
        with wave.open(BytesIO(data), "rb") as stream:
            frames = stream.getnframes()
            if (stream.getnchannels() != 1 or stream.getsampwidth() != 2 or stream.getframerate() != 24000
                    or not 0 < frames <= 24000 * MAX_SECONDS or len(stream.readframes(frames)) != frames * 2):
                raise ValueError("Expected nonempty 24 kHz mono PCM16 from Qwen3-TTS")
    except (EOFError, wave.Error) as error:
        raise ValueError("Invalid Qwen3-TTS WAV output") from error
    return data
