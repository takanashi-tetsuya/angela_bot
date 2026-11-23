"""Local, cancellable speech recognition and synthesis for desktop sessions."""

import base64
from io import BytesIO
import os
from pathlib import Path
import re
import sys
import sysconfig
from tempfile import TemporaryDirectory
import wave

from packages.protocol.contracts.paths import application_home
from . import find_executable, run_local
from .lipsync import mouth_frames
from .settings import option

RATE = 16000
MAX_RECORDING = RATE * 2 * 30
CHUNK_BYTES = 16 * 1024
MAX_PLAYBACK_SECONDS = 120
MAX_TEXT = 1200
_JA = re.compile(r"[\u3040-\u30ff]")
_CJK = re.compile(r"[\u3400-\u9fff]")


class SynthesisError(Exception):
    """A stage-specific message suitable for publication on the desktop event bus."""


def synthesis_backend(backend: str | None = None) -> str:
    if backend is None:
        try:
            backend = option("backend", "ANGELA_TTS_BACKEND", "system")
        except (OSError, ValueError) as exc:
            raise SynthesisError("無法讀取 local_assets/voice/profile.toml 的語音引擎設定。") from exc
    if backend not in {"system", "qwen", "qwen-luna"}:
        raise SynthesisError("未知的語音引擎。可選 system、qwen 或 qwen-luna。")
    return backend


async def recognize(pcm: bytes, *, language: str = "auto") -> str:
    """Accept only raw mono 16 kHz signed little-endian PCM from the desktop."""
    if not 0 < len(pcm) <= MAX_RECORDING or len(pcm) % 2:
        raise ValueError("Invalid microphone audio")
    if language not in {"auto", "zh", "ja"}:
        raise ValueError("Unsupported recognition language")
    if not any(pcm):
        return ""
    models_dir = application_home() / "data/models/whisper"
    model = models_dir / "ggml-small-q5_1.bin"
    if override := os.getenv("ANGELA_WHISPER_MODEL"):
        model = Path(override)
    elif not model.is_file():
        model = models_dir / "ggml-tiny-q5_1.bin"
    if not model.is_file():
        raise FileNotFoundError("Install a multilingual whisper.cpp model")
    with TemporaryDirectory(prefix="angela-listen-") as folder:
        wav, output = Path(folder, "voice.wav"), Path(folder, "result")
        with wave.open(str(wav), "wb") as stream:
            stream.setparams((1, 2, RATE, 0, "NONE", ""))
            stream.writeframes(pcm)
        await run_local([find_executable("whisper-cli"), "-m", model, "-f", wav, "-l", language,
                         "-ng", "-t", "4", "-nt", "-otxt", "-of", output], timeout=60)
        return output.with_suffix(".txt").read_text(encoding="utf-8").strip()[:4096]


def _japanese_engine():
    """Use an OS package or the same packages installed under this virtualenv."""
    prefix = Path(sys.prefix) / "opt/open-jtalk/usr"
    if (prefix / "bin/open_jtalk").is_file():
        executable = str(prefix / "bin/open_jtalk")
        env = dict(os.environ, LD_LIBRARY_PATH=str(prefix / "lib" / sysconfig.get_config_var("MULTIARCH")))
    else:
        executable, prefix, env = find_executable("open_jtalk"), Path("/usr"), None
    dictionary = Path(os.getenv("ANGELA_JTALK_DICTIONARY") or
                      prefix.parent / "var/lib/mecab/dic/open-jtalk/naist-jdic")
    voice = Path(os.getenv("ANGELA_JTALK_VOICE") or
                 prefix / "share/hts-voice/nitech-jp-atr503-m001/nitech_jp_atr503_m001.htsvoice")
    if not (dictionary / "sys.dic").is_file() or not voice.is_file():
        raise FileNotFoundError("Install Open JTalk's NAIST dictionary and NIT ATR503 M001 voice")
    return executable, dictionary, voice, env


def _language(text: str, japanese: bool) -> str:
    if japanese or _JA.search(text):
        return "ja"
    return "zh" if _CJK.search(text) else "en"


async def synthesize_segment(text: str, *, japanese: bool, emotion: str = "neutral",
                             intensity: float = 0.0, backend: str | None = None) -> bytes:
    """Return the final mono PCM16 WAV whose bytes drive both playback and the mouth."""
    backend = synthesis_backend(backend)
    language = _language(text, japanese)
    if backend in {"qwen", "qwen-luna"}:
        from . import qwen

        try:
            wav = await qwen.synthesize(text, language=language, emotion=emotion, intensity=intensity)
        except TimeoutError as exc:
            raise SynthesisError("Qwen3-TTS 女性語音合成逾時。") from exc
        except (OSError, RuntimeError, ValueError, wave.Error, EOFError) as exc:
            raise SynthesisError("Qwen3-TTS 女性語音合成失敗，請檢查本機模型與推理程式。") from exc
        if backend == "qwen-luna":
            from . import rvc

            try:
                wav = await rvc.convert(wav)
            except TimeoutError as exc:
                raise SynthesisError("Luna 音色轉換逾時。") from exc
            except (OSError, RuntimeError, ValueError, wave.Error, EOFError) as exc:
                raise SynthesisError("Luna 音色轉換失敗，請檢查本機 RVC 模型與推理程式。") from exc
        return wav
    with TemporaryDirectory(prefix="angela-speak-") as folder:
        wav = Path(folder, "voice.wav")
        if language == "ja":
            exe, dictionary, voice, env = _japanese_engine()
            argv = [exe, "-x", dictionary, "-m", voice, "-ow", wav]
        else:
            voice_args = ["-v", "cmn+f2", "-s", "145"] if language == "zh" else ["-v", "en"]
            argv, env = [find_executable("espeak-ng"), "-b", "1", *voice_args, "-w", wav, "--stdin"], None
        await run_local(argv, input_data=(text + "\n").encode("utf-8"), env=env)
        return wav.read_bytes()


def segments(text, *, group_sentences=False, japanese=False):
    """Keep native inference bounded and avoid reloading models for adjacent short sentences."""
    pending = ""
    for clause in re.findall(r"[^。！？.!?\n]+[。！？.!?]*|[。！？.!?]+", text):
        for offset in range(0, len(clause), 120):
            segment = clause[offset:offset + 120].strip()
            if not segment:
                continue
            if not group_sentences:
                yield segment
                continue
            if pending:
                separator = " " if pending[-1].isascii() and segment[0].isascii() else ""
                if (len(pending) + len(separator) + len(segment) <= 120
                        and _language(pending, japanese) == _language(segment, japanese)):
                    pending += separator + segment
                    continue
                yield pending
            pending = segment
    if pending:
        yield pending


def playback_data(wav):
    with wave.open(BytesIO(wav), "rb") as stream:
        if stream.getnchannels() != 1 or stream.getsampwidth() != 2 or not 8000 <= stream.getframerate() <= 48000:
            raise ValueError("Unsupported local speech output")
        rate = stream.getframerate()
        if not 0 < stream.getnframes() <= rate * MAX_PLAYBACK_SECONDS:
            raise ValueError("Invalid local speech duration")
        pcm = stream.readframes(stream.getnframes())
        if len(pcm) != stream.getnframes() * 2:
            raise ValueError("Truncated local speech")
    envelope = [round(frame.mouth_open, 3) for frame in mouth_frames(wav)]
    return rate, pcm, envelope


def encode_chunk(data):
    return base64.b64encode(data).decode("ascii")
