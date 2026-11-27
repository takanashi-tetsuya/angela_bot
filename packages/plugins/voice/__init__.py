"""Angela's local Stellar Japanese voice plugin."""
import asyncio
from functools import cached_property, lru_cache
import hashlib
from io import BytesIO
import json
from math import isfinite
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import warnings
import wave

from packages.protocol.contracts.paths import application_home
from packages.protocol.contracts.voice import SpeechRequest, VoiceAssetError, VoicePlugin

EMOTIONS = ("neutral", "angry", "happy", "sad", "surprised", "soft", "excited")
_RELATED_STYLE = {"relaxed": "soft", "curious": "surprised", "confused": "surprised"}
RATE = 24000
WORKER = Path(__file__).with_name("worker.py")


def generation_style(emotion: str, intensity: float) -> str:
    if not isinstance(emotion, str):
        raise ValueError("Expected an emotion label")
    style = _RELATED_STYLE.get(emotion, emotion)
    if style not in EMOTIONS:
        raise ValueError(f"Unsupported Stellar emotion: {emotion}")
    if type(intensity) not in (int, float) or not isfinite(intensity) or not 0 <= intensity <= 1:
        raise ValueError("Speech emotion intensity must be between 0 and 1")
    # The bundle exposes categorical styles with separately calibrated LoRA
    # strengths in the exported manifest. Applying the avatar's intensity again changes the voice.
    return style if intensity else "neutral"


def _playable_wav(path: Path) -> bytes:
    import numpy as np
    from scipy.io import wavfile

    if path.stat().st_size > RATE * 120 * 4 + 4096:
        raise ValueError("Stellar output exceeds the 120-second segment limit")
    with warnings.catch_warnings():
        # libsndfile adds a PEAK metadata chunk to its IEEE float output.
        warnings.filterwarnings("ignore", message=r"Chunk \(non-data\) not understood",
                                category=wavfile.WavFileWarning)
        rate, samples = wavfile.read(path)
    if (rate != RATE or samples.dtype != np.float32 or samples.ndim != 1
            or not 0 < samples.size <= RATE * 120 or not np.isfinite(samples).all()):
        raise ValueError("Expected finite, mono 24 kHz float32 audio from Stellar")
    peak = float(np.max(np.abs(samples)))
    if not peak:
        raise ValueError("Stellar produced a silent segment")
    # Keep relative levels, pauses and timing. Attenuate only over-range samples
    # as a group so PCM16 encoding doesn't clip the peaks.
    pcm = np.rint(samples / max(1.0, peak) * 32768).clip(-32768, 32767).astype("<i2")
    result = BytesIO()
    with wave.open(result, "wb") as stream:
        stream.setparams((1, 2, RATE, 0, "NONE", ""))
        stream.writeframes(pcm.tobytes())
    return result.getvalue()


def _stamp(path):
    try:
        stat = path.stat()
    except FileNotFoundError as exc:
        raise VoiceAssetError(f"Missing Stellar file: {path}") from exc
    return (str(path), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


@lru_cache(maxsize=128)
def _digest(stamp):
    with Path(stamp[0]).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


@lru_cache(maxsize=8)
def _manifest(stamp):
    data = json.loads(Path(stamp[0]).read_text(encoding="utf-8"))
    try:
        if (data["format"] != 1 or not isinstance(data["version"], str)
                or set(data["styles"]) != set(EMOTIONS)
                or not {"base/config.json", "base/model.safetensors", "base/speech_tokenizer/model.safetensors"} <= data["files"].keys()):
            raise ValueError("Incomplete Stellar manifest")
        for name, checksum in data["files"].items():
            path = Path(name)
            if path.is_absolute() or ".." in path.parts or not isinstance(checksum, str) or len(checksum) != 64:
                raise ValueError(f"Invalid Stellar file entry: {name}")
        for name, style in data["styles"].items():
            needs_adapter = name not in {"neutral", "angry"}
            if (("adapter" in style) != needs_adapter or style["reference"] not in data["files"]
                    or not isinstance(style["transcript"], str)
                    or not style["transcript"] or type(style["seed"]) is not int or not 0 <= style["seed"] < 2**31
                    or ("adapter" in style and (style["adapter"] not in data["files"] or not 0 <= style["strength"] <= 1))):
                raise ValueError("Invalid Stellar emotion entry")
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("Malformed Stellar manifest") from exc
    return data


class StellarVoice(VoicePlugin):
    id = "stellar"

    def __init__(self, root: Path, *, run_process):
        self._run_process = run_process
        self.root = root
        self.python = root / "runtime/bin/python"
        self.manifest = root / "manifest.json"

    @cached_property
    def manifest_stamp(self):
        return _stamp(self.manifest)

    @cached_property
    def data(self):
        return _manifest(self.manifest_stamp)

    @property
    def version(self):
        return self.data["version"]

    def status(self):
        try:
            data = self.data
            if not os.access(self.python, os.X_OK):
                raise FileNotFoundError(f"Missing executable {self.python}")
            (self.root / "runtime/stellar-runtime.lock").stat()
            for name in data["files"]:
                (self.root / name).stat()
            return {"id": self.id, "version": self.version, "available": True}
        except (OSError, ValueError) as exc:
            return {"id": self.id, "available": False, "error": str(exc)}

    def _selection(self, request):
        if request.language != "ja":
            raise ValueError("Stellar requires Japanese")
        if not isinstance(request.text, str) or not request.text.strip() or "\0" in request.text or len(request.text) > 1200:
            raise ValueError("Expected 1..1200 characters of speech")
        name = generation_style(request.emotion, request.intensity)
        if request.seed is not None and (type(request.seed) is not int or not 0 <= request.seed < 2**31):
            raise ValueError("Invalid speech seed")
        style = self.data["styles"][name]
        return name, dict(style, seed=style["seed"] if request.seed is None else request.seed)

    def performance(self, request):
        name, style = self._selection(request)
        return {"plugin": self.id, "version": self.version, "emotion": request.emotion,
                "intensity": request.intensity, "style": name, "seed": style["seed"]}

    def _assets(self, style):
        names = [name for name in self.data["files"] if name.startswith("base/")]
        names.append(style["reference"])
        if "adapter" in style:
            names.append(style["adapter"])
        return [(name, _stamp(self.root / name)) for name in names]

    def cache_identity(self, request):
        _, style = self._selection(request)
        return [self.performance(request), _digest(self.manifest_stamp), _stamp(self.python),
                _stamp(self.root / "runtime/stellar-runtime.lock"), _stamp(WORKER), _stamp(Path(__file__)), self._assets(style)]

    def _verify(self, style):
        for name, stamp in self._assets(style):
            if _digest(stamp) != self.data["files"][name]:
                raise VoiceAssetError(f"Stellar checksum mismatch: {name}")

    async def synthesize(self, request):
        _, style = self._selection(request)
        await asyncio.to_thread(self._verify, style)
        env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "LC_ALL", "CUDA_VISIBLE_DEVICES", "TMPDIR")
               if k in os.environ}
        env.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
                   NUMBA_CACHE_DIR=str(application_home() / ".cache/voice/stellar/numba"))
        with TemporaryDirectory(prefix="angela-stellar-") as folder:
            output = Path(folder, "speech.wav")
            await self._run_process(
                [self.python, "-I", "-B", WORKER, self.root, output],
                input_data=json.dumps(dict(style, text=request.text)).encode(),
                cwd=folder, env=env, timeout=180,
            )
            return await asyncio.to_thread(_playable_wav, output)
