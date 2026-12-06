"""Operator configuration shared by the source launcher and application entry points."""
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
import re
import math


@dataclass(frozen=True)
class KnowledgeLibrary:
    name: str
    path: Path
    readers: tuple[str, ...]


@dataclass(frozen=True)
class Deployment:
    model_mode: str = "auto"
    model_profile: str = ""
    embedding: str = "lexical"
    libraries: tuple[KnowledgeLibrary, ...] = ()
    environment: tuple[tuple[str, str], ...] = ()


def read_deployment(home: Path) -> Deployment:
    path = home / "config.toml"
    try:
        info = path.stat()
    except FileNotFoundError:
        return Deployment()
    return _read(path, info.st_mtime_ns, info.st_size)


def _table(value, name, allowed=None):
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be a TOML table")
    if allowed is not None and (unknown := value.keys() - allowed):
        raise ValueError(f"Unknown {name} setting: {', '.join(sorted(unknown))}")
    return value


def _setting(value, label):
    if type(value) is bool:
        return str(value).lower()
    if isinstance(value, list) and all(isinstance(item, str) and item and "," not in item for item in value):
        return ",".join(value)
    if isinstance(value, str) or type(value) is int or (type(value) is float and math.isfinite(value)):
        return str(value)
    raise ValueError(f"Invalid {label} setting")


@lru_cache(maxsize=8)
def _read(path, mtime, size):
    import tomllib
    from .adapter_registry import ADAPTER_SPECS

    with path.open("rb") as stream:
        raw = tomllib.load(stream)
    _table(raw, "deployment", {"schema_version", "models", "memory", "platforms", "voice"})
    if type(raw.get("schema_version")) is not int or raw["schema_version"] != 1:
        raise ValueError("config.toml schema_version must be 1")
    models = _table(raw.get("models", {}), "models", {"mode", "profile"})
    mode, profile = models.get("mode", "auto"), models.get("profile", "")
    if mode not in ("auto", "local", "configured") or not isinstance(profile, str):
        raise ValueError("models requires mode auto, local or configured and an optional profile path")
    memory = _table(raw.get("memory", {}), "memory", {"embedding", "libraries", "timezone", "dialog_directory"})
    embedding = memory.get("embedding", "lexical")
    if embedding not in ("lexical", "bge-m3"):
        raise ValueError("memory.embedding must be lexical or bge-m3")
    libraries = []
    for name, attrs in _table(memory.get("libraries", {}), "memory.libraries").items():
        attrs = _table(attrs, f"memory.libraries.{name}", {"path", "readers"})
        source, readers = attrs.get("path"), attrs.get("readers")
        if (not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name) or not isinstance(source, str) or not source
                or not isinstance(readers, list) or not readers
                or not all(isinstance(item, str) and (item == "*" or ":" in item) for item in readers)):
            raise ValueError(f"Library {name} needs a source path and an explicit reader list")
        libraries.append(KnowledgeLibrary(name, path.parent / Path(source).expanduser(), tuple(readers)))

    environment = {spec.enable_env: "false" for spec in ADAPTER_SPECS}
    for key, legacy in (("dialog_directory", "AEVNEMA_DIALOG_DIR"), ("timezone", "AEVNEMA_DIALOG_TIMEZONE")):
        if key in memory:
            environment[legacy] = _setting(memory[key], f"memory.{key}")
    specs = {spec.name: spec for spec in ADAPTER_SPECS}
    for name, attrs in _table(raw.get("platforms", {}), "platforms", specs.keys()).items():
        spec = specs[name]
        attrs = _table(attrs, f"platforms.{name}")
        for key, value in attrs.items():
            label = f"platforms.{name}.{key}"
            if not re.fullmatch(r"[a-z][a-z0-9_]*", key):
                raise ValueError(f"Invalid {label} setting")
            target = spec.enable_env if key == "enabled" else f"{name.upper()}_{key.upper()}"
            if key.endswith("_env"):
                if not isinstance(value, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]*", value):
                    raise ValueError(f"{label} must name a process environment variable")
                environment[target[:-4]] = "$" + value
            elif re.search(r"(?:secret|password|token|invite|api_key|private_key)$", key):
                raise ValueError(f"Use {label}_env for credential references")
            else:
                environment[target] = _setting(value, label)
    for key, value in _table(raw.get("voice", {}), "voice").items():
        if not re.fullmatch(r"(?:backend|stellar_[a-z0-9_]+|qwen_[a-z0-9_]+|whisper_model)", key):
            raise ValueError(f"Unknown voice setting: {key}")
        target = "ANGELA_TTS_BACKEND" if key == "backend" else f"ANGELA_{key.upper()}"
        environment[target] = _setting(value, f"voice.{key}")
    return Deployment(mode, profile, embedding, tuple(libraries), tuple(environment.items()))
