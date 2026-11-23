"""Turn PCM WAV audio into timed mouth openings for avatar.state events."""

import io
import struct
import wave
from collections.abc import Iterator
from dataclasses import dataclass
from math import sqrt


@dataclass(frozen=True)
class MouthFrame:
    time_seconds: float
    mouth_open: float


def mouth_frames(audio: bytes, *, frame_ms: int = 40) -> Iterator[MouthFrame]:
    if frame_ms <= 0:
        raise ValueError("frame_ms must be positive")
    with wave.open(io.BytesIO(audio), "rb") as recording:
        if recording.getsampwidth() != 2:
            raise ValueError("Expected 16-bit PCM WAV audio")
        rate = recording.getframerate()
        size = max(1, round(rate * frame_ms / 1000))
        offset = 0
        while chunk := recording.readframes(size):
            samples = len(chunk) // 2
            energy = sum(value * value for (value,) in struct.iter_unpack("<h", chunk))
            # Typical voice RMS is well below full scale. Saturate at one quarter.
            opening = min(1.0, sqrt(energy / samples) / 8192.0)
            yield MouthFrame(offset / rate, opening)
            offset += samples // recording.getnchannels()
        yield MouthFrame(offset / rate, 0.0)
