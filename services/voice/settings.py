"""Local voice deployment choices, shared by the desktop and offline auditions."""
import os
import tomllib

from packages.protocol.contracts.paths import application_home


def option(key: str, env_name: str, default: str) -> str:
    if env_name in os.environ:
        return os.environ[env_name]
    path = application_home() / "local_assets/voice/profile.toml"
    try:
        with path.open("rb") as stream:
            value = tomllib.load(stream).get(key, default)
    except FileNotFoundError:
        return default
    if not isinstance(value, str):
        raise ValueError(f"Expected a string for {key} in local_assets/voice/profile.toml")
    return value
