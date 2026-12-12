"""Turn reply text into speakable clauses and WAV output into playable clips with mouth shapes."""
from __future__ import annotations

import io
import math
import re
import struct
import wave
from dataclasses import dataclass

FRAME_MS = 40              # the desktop samples mouth openings every 40 ms
MAX_CLAUSE = 120           # the desktop accepts at most 120 characters per spoken segment
MAX_SECONDS = 120
_SENTENCE_END = re.compile(r"""(?:[。！？!?]+|\.(?=\s|$)|\n+)[」』”’")\]]*""")
_SOFT_BREAK = re.compile(r"[、，,；;]")


def speech_clauses(text: str) -> list[str]:
    """Split a reply into sentence-sized pieces of at most MAX_CLAUSE characters."""
    clauses: list[str] = []
    rest = text.strip()
    while rest:
        boundary = _SENTENCE_END.search(rest, 0, min(MAX_CLAUSE, len(rest)))
        if not boundary and len(rest) > MAX_CLAUSE:
            boundary = _SOFT_BREAK.search(rest, 20, MAX_CLAUSE)
        if boundary:
            cut = boundary.end()
        elif len(rest) > MAX_CLAUSE:
            cut = max((rest.rfind(mark, 32, MAX_CLAUSE) for mark in " 、，,"), default=-1)
            cut = cut + 1 if cut > 0 else MAX_CLAUSE
        else:
            cut = len(rest)
        clause, rest = rest[:cut].strip(), rest[cut:].lstrip()
        if clause and any(ch.isalnum() for ch in clause):
            clauses.append(clause)
    return clauses


@dataclass(frozen=True, slots=True)
class Clip:
    rate: int
    pcm: bytes              # mono signed 16-bit little-endian
    mouth: list[float]      # one opening per FRAME_MS, ending with a closed mouth

    @property
    def seconds(self) -> float:
        return len(self.pcm) / (2 * self.rate)


def _envelope(pcm: bytes, rate: int) -> list[float]:
    size = max(1, round(rate * FRAME_MS / 1000)) * 2
    frames = []
    for start in range(0, len(pcm), size):
        chunk = pcm[start:start + size]
        samples = len(chunk) // 2
        if not samples:
            continue
        energy = sum(value * value for (value,) in struct.iter_unpack("<h", chunk))
        # Speech RMS rarely nears full scale; saturate at a quarter of it.
        frames.append(round(min(1.0, math.sqrt(energy / samples) / 8192.0), 3))
    return frames + [0.0]


def prepare_clip(wav: bytes) -> Clip:
    """Validate mono PCM16 WAV, trim long leading and trailing silence, and compute the mouth."""
    try:
        with wave.open(io.BytesIO(wav), "rb") as stream:
            rate, frames = stream.getframerate(), stream.getnframes()
            if stream.getnchannels() != 1 or stream.getsampwidth() != 2 or not 8000 <= rate <= 48000:
                raise ValueError("expected mono 16-bit speech between 8 and 48 kHz")
            if not 0 < frames <= rate * MAX_SECONDS:
                raise ValueError("speech segment is empty or too long")
            pcm = stream.readframes(frames)
    except (EOFError, wave.Error) as exc:
        raise ValueError("invalid WAV from the speech engine") from exc
    if len(pcm) != frames * 2:
        raise ValueError("truncated WAV from the speech engine")
    mouth = _envelope(pcm, rate)
    # Engines can pad a short line with most of a second of near silence. Trim in whole
    # frames so the caption, the sound and the lips start together.
    if max(mouth) >= 0.02:
        voiced = [i for i, value in enumerate(mouth[:-1]) if value >= 0.003]
        count = len(mouth) - 1
        start = voiced[0] - 2 if voiced[0] >= 7 else 0
        stop = voiced[-1] + 5 if count - voiced[-1] - 1 >= 10 else count
        if start or stop < count:
            block = 2 * max(1, round(rate * FRAME_MS / 1000))
            pcm = pcm[start * block:stop * block]
            mouth = mouth[start:stop] + [0.0]
    return Clip(rate, pcm, mouth)


def pcm16_wav(pcm: bytes, rate: int) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as stream:
        stream.setparams((1, 2, rate, 0, "NONE", "NONE"))
        stream.writeframes(pcm)
    return out.getvalue()
