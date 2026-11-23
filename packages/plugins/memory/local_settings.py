"""Resolve operator-owned memory settings in a checkout or installed application."""
import os
from pathlib import Path

from packages.protocol.contracts.paths import application_home


_PLUGIN_DIRECTORIES = (Path("packages/plugins/memory"), Path("plugins/memory"))
_MODEL_CONFIG = Path("config/model_config.toml")


def model_config_path(project_root=None, *, configured=None) -> Path:
    """Prefer an explicit operator path, then the current or legacy home layout."""
    root = application_home() if project_root is None else Path(project_root).resolve()
    if configured is not None:
        if not configured.strip():
            raise ValueError("SENNMEM_MODEL_CONFIG must be a nonempty path")
        return root / Path(configured).expanduser()
    for directory in _PLUGIN_DIRECTORIES:
        candidate = root / directory / _MODEL_CONFIG
        if candidate.is_file():
            return candidate
    return root / _PLUGIN_DIRECTORIES[0] / _MODEL_CONFIG


def local_option(name, default=None, *, environ=None, env_path=None, reject_duplicates=False):
    """Read one literal setting, without exporting or interpolating any file values.

    The process environment wins. An explicit file replaces home discovery.
    Older plugin-local files supply options absent from the application .env.
    """
    environment = os.environ if environ is None else environ
    if name in environment:
        return environment[name]
    if env_path is None:
        root = application_home()
        paths = [root / ".env", *(root / directory / ".env" for directory in _PLUGIN_DIRECTORIES)]
    else:
        paths = [Path(env_path)]
    for path in paths:
        if not path.is_file():
            continue
        value = None
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                key, separator, setting = line.partition("=")
                if separator and key.strip() == name:
                    if reject_duplicates and value is not None:
                        raise ValueError(f"{name} must appear only once in .env")
                    value = setting.strip().strip("\"'")
        if value is not None:
            return value
    return default
