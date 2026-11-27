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

from . import CAPTURE_RATE as RATE, CAPTURE_WINDOW_BYTES as MAX_RECORDING, find_executable, run_local
from .lipsync import mouth_frames
from .settings import option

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
            backend = option("backend", "ANGELA_TTS_BACKEND", "stellar")
        except (OSError, ValueError) as exc:
            raise SynthesisError("無法讀取 local_assets/voice/profile.toml 的語音引擎設定。") from exc
    if backend not in {"system", "stellar", "qwen", "qwen-custom", "qwen-luna", "qwen-luna-trained", "qwen-luna-direct"}:
        raise SynthesisError("未知的語音引擎。可選 system、stellar、qwen、qwen-custom、qwen-luna、qwen-luna-trained 或 qwen-luna-direct。")
    return backend


async def recognize(pcm: bytes, *, language: str = "auto") -> str:
    """Accept only raw mono 16 kHz signed little-endian PCM from the desktop."""
    from .asr import recognize_pcm
    return await recognize_pcm(pcm, language, preview=False)


async def recognize_preview(pcm: bytes, *, language: str) -> str:
    """Use the smaller local model for revisable hypotheses during an utterance."""
    from .asr import recognize_pcm
    return await recognize_pcm(pcm, language, preview=True)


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
                             intensity: float = 0.0, backend: str | None = None,
                             luna_session=None, voice_plugin=None) -> bytes:
    """Return the final mono PCM16 WAV whose bytes drive both playback and the mouth."""
    backend = synthesis_backend(backend)
    language = _language(text, japanese)
    if backend == "stellar":
        from packages.protocol.contracts.voice import SpeechRequest, VoiceAssetError
        from services.core.plugin_manager import load_voice
        try:
            plugin = voice_plugin or load_voice()
            return await plugin.synthesize(SpeechRequest(text, language, emotion, intensity))
        except TimeoutError as exc:
            raise SynthesisError("Angela 情緒聲線合成逾時。") from exc
        except VoiceAssetError as exc:
            raise SynthesisError(f"Angela emotions_v1 聲音插件無法合成。{exc}") from exc
        except (OSError, RuntimeError, ValueError, wave.Error, EOFError) as exc:
            raise SynthesisError("Angela emotions_v1 聲音插件無法合成，請確認本機模型與推理環境。") from exc
    if backend != "system":
        from . import qwen

        try:
            synthesize = {"qwen-custom": qwen.synthesize_custom,
                          "qwen-luna-direct": qwen.synthesize_luna_direct}.get(backend, qwen.synthesize)
            options = {}
            if backend == "qwen-luna" and language == "ja":
                options["seed"] = qwen.LUNA_REFERENCE_SEED
            elif backend == "qwen-luna-trained":
                options["speaker_embedding"] = qwen.trained_luna_speaker()
            wav = await synthesize(text, language=language, emotion=emotion, intensity=intensity, **options)
        except TimeoutError as exc:
            raise SynthesisError("Qwen3-TTS 女性語音合成逾時。") from exc
        except (OSError, RuntimeError, ValueError, wave.Error, EOFError) as exc:
            raise SynthesisError("Qwen3-TTS 女性語音合成失敗，請檢查本機模型與推理程式。") from exc
        if backend == "qwen-luna":
            from . import rvc

            try:
                convert = luna_session.convert if luna_session is not None else rvc.convert
                wav = await convert(wav)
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


_SENTENCE_END = re.compile(r"""(?:[。！？!?]+|\.(?=\s)|\n+)[」』”’")\]]*""")


_SOFT_BREAK = re.compile(r"[、，,；;]")


def ready_clauses(text: str, *, final: bool = False) -> tuple[list[str], str]:
    """Consume complete speech units, leaving unstable trailing words for the next delta."""
    ready = []
    while text:
        boundary = _SENTENCE_END.search(text, 0, min(120, len(text)))
        if not boundary and len(text) > 20:
            # A long explanation can start playing at a natural clause break.
            boundary = _SOFT_BREAK.search(text, 20, min(120, len(text)))
        if boundary:
            cut = boundary.end()
        elif len(text) >= 120:
            # Preserve words where possible in an unusually long unpunctuated passage.
            cut = max((text.rfind(mark, 32, 120) for mark in " ，,；;、"), default=-1)
            cut = cut + 1 if cut >= 0 else 120
        elif final:
            cut = len(text)
        else:
            break
        clause, text = text[:cut].strip(), text[cut:]
        if clause:
            ready.append(clause)
    return ready, text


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
    frame_ms = 40  # The wire format and Godot both sample mouth weights every 40 ms.
    envelope = [round(frame.mouth_open, 3) for frame in mouth_frames(wav, frame_ms=frame_ms)]
    # Qwen sometimes pads even a one-word reply with 0.5–0.9 seconds of near
    # silence. Trim in whole mouth frames so captions, audible time and lip sync
    # start together. Leave headroom around quiet consonants and preserve pauses
    # between words. A weak or silent clip has no reliable speech boundary.
    if max(envelope) >= .02:
        voiced = [i for i, value in enumerate(envelope[:-1]) if value >= .003]
        first, last = voiced[0], voiced[-1]
        frames = len(envelope) - 1
        start = first - 2 if first >= 7 else 0
        stop = last + 5 if frames - last - 1 >= 10 else frames
        if start or stop < frames:
            block_bytes = 2 * max(1, round(rate * frame_ms / 1000))
            pcm = pcm[start * block_bytes:stop * block_bytes]
            envelope = envelope[start:stop] + [0.0]
    return rate, pcm, envelope


def encode_chunk(data):
    return base64.b64encode(data).decode("ascii")
