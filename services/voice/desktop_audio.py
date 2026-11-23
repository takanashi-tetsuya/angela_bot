"""Local, cancellable speech recognition and synthesis for desktop sessions."""

import asyncio
import base64
from contextlib import suppress
from io import BytesIO
import os
from pathlib import Path
import re
import sys
import sysconfig
from tempfile import TemporaryDirectory
import wave

from packages.protocol.contracts.paths import application_home
from . import find_executable
from .lipsync import mouth_frames

RATE = 16000
MAX_RECORDING = RATE * 2 * 30
CHUNK_BYTES = 16 * 1024
MAX_PLAYBACK_SECONDS = 120
MAX_TEXT = 1200
_JA = re.compile(r"[\u3040-\u30ff]")
_CJK = re.compile(r"[\u3400-\u9fff]")


async def _run(command, *, input_data=None, env=None, timeout=45):
    child = await asyncio.create_subprocess_exec(
        *command, stdin=asyncio.subprocess.PIPE if input_data is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL, env=env,
    )
    try:
        async with asyncio.timeout(timeout):
            await child.communicate(input_data)
        if child.returncode:
            raise OSError("Local speech engine failed")
    finally:
        if child.returncode is None:
            with suppress(ProcessLookupError):
                child.kill()
            await child.wait()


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
        await _run([find_executable("whisper-cli"), "-m", model, "-f", wav, "-l", language,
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


async def synthesize_segment(text: str, *, japanese: bool) -> bytes:
    with TemporaryDirectory(prefix="angela-speak-") as folder:
        wav = Path(folder, "voice.wav")
        # Kana or an explicit Japanese recording selects Open JTalk.
        use_japanese = _JA.search(text) or japanese
        if use_japanese:
            exe, dictionary, voice, env = _japanese_engine()
            argv = [exe, "-x", dictionary, "-m", voice, "-ow", wav]
        else:
            voice_args = ["-v", "cmn+f2", "-s", "145"] if _CJK.search(text) else ["-v", "en"]
            argv, env = [find_executable("espeak-ng"), "-b", "1", *voice_args, "-w", wav, "--stdin"], None
        await _run(argv, input_data=(text + "\n").encode("utf-8"), env=env)
        return wav.read_bytes()


def segments(text):
    """Preserve punctuation and keep startup latency and per-segment storage bounded."""
    for clause in re.findall(r"[^。！？.!?\n]+[。！？.!?]*|[。！？.!?]+", text):
        for offset in range(0, len(clause), 120):
            segment = clause[offset:offset + 120].strip()
            if segment:
                yield segment


def playback_data(wav):
    with wave.open(BytesIO(wav), "rb") as stream:
        if stream.getnchannels() != 1 or stream.getsampwidth() != 2 or not 8000 <= stream.getframerate() <= 48000:
            raise ValueError("Unsupported local speech output")
        rate = stream.getframerate()
        if stream.getnframes() > rate * MAX_PLAYBACK_SECONDS:
            raise ValueError("Local speech segment is too long")
        pcm = stream.readframes(stream.getnframes())
    envelope = [round(frame.mouth_open, 3) for frame in mouth_frames(wav)]
    return rate, pcm, envelope


def encode_chunk(data):
    return base64.b64encode(data).decode("ascii")
