"""The character Angela plays: a data file, rendered into the system prompt."""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path


@dataclass(frozen=True, slots=True)
class Persona:
    name: str
    reply_language: str
    description: str
    style: str
    greeting: str = ""
    perspective: dict[str, str] = field(default_factory=dict)
    voice: dict[str, str] = field(default_factory=dict)

    def render(self) -> str:
        lines = [f"Name: {self.name}", f"Description: {self.description}", f"Speaking style: {self.style}"]
        lines += [f"{key.capitalize()}: {value}" for key, value in self.perspective.items()]
        lines += [f"Voice ({key}): {value}" for key, value in self.voice.items()]
        return "\n".join(lines)


def load_persona(name_or_path: str) -> Persona:
    """Load a built-in persona by name (``angela``) or a TOML file by path."""

    path = Path(name_or_path).expanduser()
    if path.suffix == ".toml" and path.is_file():
        raw = path.read_bytes()
    else:
        raw = resources.files("angela.persona").joinpath(f"{name_or_path}.toml").read_bytes()
    data = tomllib.loads(raw.decode("utf-8"))
    return Persona(
        name=data["name"],
        reply_language=data.get("reply_language", "Japanese"),
        description=data["description"],
        style=data["style"],
        greeting=data.get("greeting", ""),
        perspective=dict(data.get("perspective", {})),
        voice=dict(data.get("voice", {})),
    )
