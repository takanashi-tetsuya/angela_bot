"""Shared CLI paths and finite JSON document I/O."""
import json
import math
from pathlib import Path


CONFIG_DIR = Path(__file__).resolve().parents[2] / "config"
# Resolve only after parsing a command that actually uses the private model configuration.
DEFAULT_MODEL_CONFIG = object()


def _finite_float(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("JSON values must be finite")
    return value


def read_json(path):
    return json.loads(Path(path).read_text(), parse_float=_finite_float,
                      parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))


def write_json(path, value):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n")
