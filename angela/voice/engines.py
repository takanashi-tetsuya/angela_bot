"""One speech interface with two engines: the Stellar emotion voice pack and the qwen_tts command."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol

from angela.config import Config, VoiceConfig
from angela.domain import VoiceOptions
from angela.infra.process import run_process
from angela.local.media import worker_binary

from .qwen import STYLES, VECTOR, QwenWorker, speaker_vector, valid_vector, vector

MAX_TEXT = 1200
log = logging.getLogger(__name__)


class SpeechError(RuntimeError):
    """A message the desktop can show when speech cannot be produced."""


class SpeechEngine(Protocol):
    name: str

    def problem(self) -> str | None:
        """Why the engine cannot speak right now, or None when it is ready."""

    def options(self) -> VoiceOptions | None:
        """Selectable voices for this engine and its loaded pack."""

    async def synthesize(self, text: str, emotion: str, intensity: float) -> bytes:
        """Return mono PCM16 WAV bytes for one clause."""


def _check_text(text: str) -> None:
    if not text.strip() or "\0" in text or len(text) > MAX_TEXT:
        raise SpeechError("朗讀文字必須是 1 到 1200 個字元")


def _child_env(**extra: str) -> dict[str, str]:
    keep = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "CUDA_VISIBLE_DEVICES", "LD_LIBRARY_PATH")
    env = {key: os.environ[key] for key in keep if key in os.environ}
    env.update(extra)
    return env


# ---- Stellar -------------------------------------------------------------
# The pack is a directory with its own Python runtime, a base Qwen3-TTS model, one
# reference clip per style and LoRA adapters, all listed with SHA-256 in manifest.json.
STELLAR_STYLES = ("neutral", "angry", "happy", "sad", "surprised", "soft", "excited")
_RELATED_STYLE = {"relaxed": "soft", "curious": "surprised", "confused": "surprised"}
WORKER = Path(__file__).with_name("stellar_worker.py")


def stellar_style(emotion: str, intensity: float) -> str:
    style = _RELATED_STYLE.get(emotion, emotion)
    return style if intensity > 0 and style in STELLAR_STYLES else "neutral"


def _stamp(path: Path) -> tuple:
    stat = path.stat()
    return (str(path), stat.st_size, stat.st_mtime_ns, stat.st_ino)


@lru_cache(maxsize=128)
def _sha256(stamp: tuple) -> str:
    with open(stamp[0], "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def read_manifest(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    try:
        if data["format"] != 1 or set(data["styles"]) != set(STELLAR_STYLES):
            raise ValueError("manifest must list exactly the seven Stellar styles")
        required = {"base/config.json", "base/model.safetensors", "base/speech_tokenizer/model.safetensors"}
        if not required <= data["files"].keys():
            raise ValueError("manifest is missing base model files")
        for name, digest in data["files"].items():
            if Path(name).is_absolute() or ".." in Path(name).parts or len(str(digest)) != 64:
                raise ValueError(f"invalid manifest file entry {name!r}")
        for name, style in data["styles"].items():
            if style["reference"] not in data["files"] or not str(style["transcript"]).strip():
                raise ValueError(f"style {name} has no reference clip")
            if not 0 <= int(style["seed"]) < 2**31:
                raise ValueError(f"style {name} has an invalid seed")
            if "adapter" in style and (style["adapter"] not in data["files"] or not 0 <= float(style["strength"]) <= 1):
                raise ValueError(f"style {name} has an invalid adapter")
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("malformed Stellar manifest") from exc
    return data


@dataclass
class StellarEngine:
    root: Path
    name: str = "stellar"

    @property
    def python(self) -> Path:
        return self.root / "runtime" / "bin" / "python"

    def manifest(self) -> dict:
        return read_manifest(self.root / "manifest.json")

    def options(self) -> VoiceOptions | None:
        return None

    def problem(self) -> str | None:
        try:
            data = self.manifest()
            if not os.access(self.python, os.X_OK):
                return f"找不到 Stellar 的執行環境：{self.python}"
            missing = [name for name in data["files"] if not (self.root / name).is_file()]
            if missing:
                return f"Stellar 缺少檔案：{missing[0]}"
        except (OSError, ValueError) as exc:
            return f"無法讀取 Stellar：{exc}"
        return None

    def _verify(self, data: dict, style: dict) -> None:
        names = [name for name in data["files"] if name.startswith("base/")]
        names += [style["reference"]] + ([style["adapter"]] if "adapter" in style else [])
        for name in names:
            if _sha256(_stamp(self.root / name)) != data["files"][name]:
                raise SpeechError(f"Stellar 檔案校驗失敗：{name}")

    async def synthesize(self, text: str, emotion: str, intensity: float) -> bytes:
        _check_text(text)
        data = await asyncio.to_thread(self.manifest)
        style = dict(data["styles"][stellar_style(emotion, intensity)])
        await asyncio.to_thread(self._verify, data, style)
        with TemporaryDirectory(prefix="angela-stellar-") as folder:
            output = Path(folder, "speech.wav")
            await run_process([self.python, "-I", "-B", WORKER, self.root, output],
                              input_data=json.dumps({**style, "text": text}).encode(), cwd=Path(folder),
                              env=_child_env(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1"), timeout=180)
            return output.read_bytes()


# ---- qwen_tts ------------------------------------------------------------
QWEN_EMOTIONS: dict[str, tuple[str | None, float]] = {
    # avatar emotion -> (engine emotion preset, tempo change at full intensity)
    "neutral": (None, 0.0), "happy": ("joy", 0.08), "sad": ("sad", -0.10), "angry": ("anger", 0.06),
    "surprised": ("surprise", 0.08), "curious": ("surprise", -0.02), "confused": ("surprise", -0.07),
    "relaxed": (None, -0.08), "soft": (None, -0.08), "excited": ("joy", 0.08),
}
QWEN_MODEL_FILES = ("config.json", "model.safetensors", "vocab.json", "merges.txt",
                    "speech_tokenizer/config.json", "speech_tokenizer/model.safetensors")
QWEN_SPEAKER = "ono_anna"
QWEN_RATE = 24000


@dataclass
class QwenEngine:
    binary: Path
    assets: Path
    model: Path
    speaker: Path | None = None
    xvector_only: bool = False
    device: str = "cpu"
    name: str = "qwen"
    worker: QwenWorker | None = None

    def options(self) -> VoiceOptions | None:
        if not self.speaker or not self.speaker.is_dir():
            return None
        styles = (name for name in STYLES if valid_vector(self.speaker / f"{name}.bin"))
        return VoiceOptions(("neutral", *styles))

    def problem(self) -> str | None:
        if not self.binary.is_file() or not os.access(self.binary, os.X_OK):
            return f"找不到 qwen_tts：{self.binary}"
        for name in QWEN_MODEL_FILES:
            path = self.model / name
            if not path.is_file() or path.stat().st_size == 0:
                return f"Qwen3-TTS 缺少模型檔案：{name}"
            if path.with_name(path.name + ".aria2").exists():
                return f"Qwen3-TTS 模型尚未下載完成：{name}"
        if self.speaker:
            try:
                if self.speaker.is_dir():
                    vector(self.speaker / "base.bin")
                elif self.speaker.suffix.lower() == ".qvoice":
                    if not self.speaker.is_file():
                        return f"找不到聲線檔案：{self.speaker}"
                else:
                    vector(self.speaker)
            except (OSError, ValueError) as exc:
                return f"Qwen3-TTS 聲線檔案錯誤：{exc}"
        return None

    def _speaker(self, emotion: str, intensity: float) -> bytes:
        if self.speaker:
            if self.speaker.is_dir():
                try:
                    return speaker_vector(self.speaker, emotion, intensity)
                except (OSError, ValueError):
                    log.warning("Voice %s unavailable, using the neutral vector", emotion)
                    return VECTOR.pack(*vector(self.speaker / "base.bin"))
            return VECTOR.pack(*vector(self.speaker))
        preset, _ = QWEN_EMOTIONS.get(emotion, (None, 0.0))
        if not preset or not intensity:
            return b""
        style = "ang" if preset == "anger" else preset
        return VECTOR.pack(*vector(self.assets / f"presets/emovoice/{QWEN_SPEAKER}_{style}.bin"))

    def argv(self, text: str, emotion: str, intensity: float, output: Path) -> list[str | Path]:
        preset, tempo = QWEN_EMOTIONS.get(emotion, (None, 0.0))
        speaker = self.speaker
        if speaker and speaker.is_dir():
            speaker = output.with_name("speaker.bin")
            speaker.write_bytes(self._speaker(emotion, intensity))
            preset = None  # the learned vector already contains the emotion
        voice: list[str | Path] = ["-s", QWEN_SPEAKER] if speaker is None else ["--load-voice", speaker]
        if self.xvector_only:
            voice += ["--xvector-only"]
        argv: list[str | Path] = [self.binary, "-d", self.model, *voice, "-l", "Japanese", "--backend", self.device,
                                  "--no-compose", "--silent", "--max-duration", "120", "--text", text, "-o", output]
        if intensity > 0 and preset:
            argv += ["--emotion", preset]
            if self.speaker is not None:
                argv += ["--emotion-strength", f"{0.25 * intensity:.3f}"]
        if intensity > 0 and tempo:
            argv += ["--rate", f"{1.0 + tempo * intensity:.3f}"]
        if self.device == "cpu" and not self.xvector_only:
            argv.append("--int8")
        return argv

    async def synthesize(self, text: str, emotion: str, intensity: float) -> bytes:
        _check_text(text)
        if problem := self.problem():
            raise SpeechError(problem)
        if self.worker is not None:
            _, tempo = QWEN_EMOTIONS.get(emotion, (None, 0.0))
            return await self.worker.synthesize(text, self._speaker(emotion, intensity), 1 + tempo * intensity)
        with TemporaryDirectory(prefix="angela-qwen-") as folder:
            output = Path(folder, "speech.wav")
            # The engine finds its emotion presets relative to its working directory.
            await run_process(self.argv(text, emotion, intensity, output), cwd=self.assets,
                              env=_child_env(), timeout=300)
            if not output.is_file() or output.stat().st_size > QWEN_RATE * 2 * 120 + 4096:
                raise SpeechError("qwen_tts 沒有產生可用的音訊")
            return output.read_bytes()


def build_engine(config: Config) -> SpeechEngine | None:
    voice: VoiceConfig = config.voice
    if voice.engine == "stellar":
        return StellarEngine(config.path(voice.stellar_dir))
    if voice.engine == "qwen":
        binary = config.path(voice.qwen_binary)
        return QwenEngine(binary=binary, assets=config.path(voice.qwen_assets) if voice.qwen_assets else binary.parent,
                          model=config.path(voice.qwen_model),
                          speaker=config.path(voice.qwen_speaker) if voice.qwen_speaker else None,
                          xvector_only=voice.qwen_xvector_only, device=voice.qwen_device)
    return None


@asynccontextmanager
async def desktop_engine(config: Config):
    engine = build_engine(config)
    if engine is None:
        yield None
        return
    if problem := engine.problem():
        log.warning("Voice unavailable: %s", problem)
    elif isinstance(engine, QwenEngine) and config.voice.resident_qwen:
        worker = QwenWorker(worker_binary(config.home), engine.model, _child_env(OPENBLAS_NUM_THREADS="1"))
        try:
            await worker.start()
            engine.worker = worker
        except (OSError, TimeoutError) as exc:
            log.warning("Cannot preload Qwen3-TTS (%s), using per-clause synthesis", exc)
    try:
        log.info("Desktop voice: %s (%s)", engine.name, config.voice.qwen_speaker or "default")
        yield engine
    finally:
        if isinstance(engine, QwenEngine) and engine.worker:
            await engine.worker.close()
