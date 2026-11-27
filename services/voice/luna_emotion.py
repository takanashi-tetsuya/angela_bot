"""Japanese Luna speaker conditioning for the native Qwen 0.6B engine."""
from math import hypot, isfinite
from pathlib import Path
import struct

from packages.protocol.contracts.paths import application_home


VECTOR = struct.Struct("<1024f")
PACKAGED_VOICES = Path(__file__).resolve().parents[2] / "packages/plugins/voice/assets"
# Curious and confused use the existing surprise style with their own speech rate.
ENDPOINT = {"happy": "happy", "sad": "sad", "angry": "angry", "surprised": "surprised",
            "curious": "surprised", "confused": "surprised", "excited": "happy"}


def read_vector(path: Path) -> tuple[float, ...]:
    with path.open("rb") as source:
        data = source.read(VECTOR.size + 1)
    if len(data) != VECTOR.size:
        raise ValueError(f"Expected a 1024-dimensional Qwen speaker embedding: {path.name}")
    values = VECTOR.unpack(data)
    if not all(map(isfinite, values)) or not any(values):
        raise ValueError(f"Invalid Qwen speaker embedding: {path.name}")
    return values


def condition(emotion: str, intensity: float, temporary_dir: Path) -> tuple[Path, bool]:
    """Return a speaker file and whether it already applies the requested emotional style."""
    assets = application_home() / "local_assets/voice/luna-emotion-v1"
    if not (assets / "base.bin").is_file():
        assets = PACKAGED_VOICES / "luna-emotion-v1"
    neutral = assets / "base.bin"
    if intensity == 0 or emotion not in ENDPOINT:
        return neutral, False
    endpoint = assets / (ENDPOINT[emotion] + ".bin")
    if intensity == 1:
        return endpoint, True
    base = read_vector(neutral)
    target = read_vector(endpoint)
    mixed = [a + (b - a) * intensity for a, b in zip(base, target)]
    length = hypot(*mixed)
    if length < 1e-8:
        raise ValueError("Degenerate Luna emotion interpolation")
    scale = hypot(*base) / length
    path = temporary_dir / "speaker.bin"
    path.write_bytes(VECTOR.pack(*(value * scale for value in mixed)))
    return path, True
