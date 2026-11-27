"""Prepared local renditions of the desktop's fixed Japanese questions."""
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import wave

from packages.protocol.contracts.paths import application_home
from . import qwen, rvc
from .settings import option

MAX_BYTES = 16 * 40000 * 2 + 4096
SAMPLE_RATES = {"qwen-luna": 40000, "qwen-custom": 24000, "stellar": 24000}


def _luna_key(text):
    home = application_home()
    binary, assets, model = qwen._paths()
    upstream = Path(os.environ.get("ANGELA_RVC_ROOT", home / ".cache/rvc/upstream")).expanduser()
    files = [binary, *(model / name for name in qwen.MODEL_FILES),
             *(home / "local_assets/voice/luna" / name for name in rvc.LUNA_FILES),
             upstream / "assets/rmvpe/rmvpe.pt", upstream / "infer/cli.py",
             *sorted((upstream / "assets/hubert_base").glob("*.*")),
             Path(qwen.__file__), Path(rvc.__file__), Path(rvc.__file__).with_name("rvc_worker.py"),
             Path(__file__).with_name("desktop_audio.py")]
    stamps = []
    for path in files:
        info = path.stat()
        stamps.append((str(path.resolve()), info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    return (text, qwen.SPEAKER, str(assets), option("qwen_device", "ANGELA_QWEN_DEVICE", "cpu"),
            os.getenv("ANGELA_RVC_PYTHON", ""), stamps)


def _custom_key(text):
    binary, assets, _ = qwen._paths()
    model, speaker = qwen.custom_voice_paths()
    # The vector is only 4096 bytes. Hash its contents; identify the much larger
    # engine and model files by resolved path, inode and modification metadata.
    with speaker.open("rb") as stream:
        vector = stream.read(4097)
    if len(vector) != 4096:
        raise ValueError("Invalid CustomVoice speaker vector")
    files = [binary, *(model / name for name in qwen.MODEL_FILES),
             Path(qwen.__file__), Path(__file__).with_name("desktop_audio.py")]
    stamps = []
    for path in files:
        info = path.stat()
        stamps.append((str(path.resolve()), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    return ("qwen-custom", text, str(assets), option("qwen_device", "ANGELA_QWEN_DEVICE", "cpu"),
            hashlib.sha256(vector).hexdigest(), stamps)


def _stellar_key(text, plugin):
    from packages.protocol.contracts.voice import SpeechRequest
    from services.core.plugin_manager import load_voice

    return ("stellar", text, (plugin or load_voice()).cache_identity(SpeechRequest(text)))


def destination(text, backend="qwen-luna", *, plugin=None):
    """Tie a prepared question to the assets used by its selected renderer."""
    if backend == "qwen-custom":
        key = _custom_key(text)
    elif backend == "qwen-luna":
        key = _luna_key(text)
    elif backend == "stellar":
        key = _stellar_key(text, plugin)
    else:
        raise ValueError("Unsupported question audio backend")
    digest = hashlib.sha256(json.dumps(key).encode()).hexdigest()
    return application_home() / ".cache/voice/visual-questions" / (digest + ".wav")


def validate_clip(data, backend):
    """Check the native PCM format and bounded duration before storing or playing."""
    if len(data) > MAX_BYTES:
        raise ValueError("Visual question clip is too large")
    rate = SAMPLE_RATES[backend]
    with wave.open(BytesIO(data)) as wav:
        frames = wav.getnframes()
        if (wav.getnchannels() != 1 or wav.getsampwidth() != 2 or wav.getframerate() != rate
                or not 0 < frames <= 16 * rate):
            raise ValueError("Unexpected visual question PCM format or duration")
        wav.setpos(frames - 1)
        if len(wav.readframes(1)) != 2:
            raise ValueError("Incomplete visual question audio")


def read(text, backend, emotion, *, plugin=None):
    # The neutral Qwen style has no strength-dependent tempo or embedding.
    # Other performances retain their live emotional conditioning.
    if backend not in SAMPLE_RATES or emotion != "neutral":
        return None
    try:
        with destination(text, backend, plugin=plugin).open("rb") as stream:
            data = stream.read(MAX_BYTES + 1)
        validate_clip(data, backend)
        return data
    except (OSError, ValueError, EOFError, wave.Error):
        pass
    return None
