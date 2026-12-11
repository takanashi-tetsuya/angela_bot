"""One configuration model, read from ``config.toml`` plus secrets from ``.env``.

Rules:
- ``config.toml`` holds every Angela setting. Nothing else is read for them.
- ``.env`` holds secrets (API keys, bot tokens) and each chat platform's own
  options under the platform's prefix (``TELEGRAM_*``, ``DISCORD_*``, ...).
  It is loaded into the process environment once, at startup.
"""
from __future__ import annotations

import os
import tomllib
from datetime import time
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class OwnerConfig(_Model):
    """The one person Angela works for. Every other sender is ignored."""

    name: str = ""
    timezone: str = "Asia/Tokyo"
    # Platform user IDs that identify the owner, e.g. {telegram = "123"}.
    ids: dict[str, list[str]] = Field(default_factory=dict)

    @field_validator("ids", mode="before")
    @classmethod
    def _listify(cls, value: object) -> object:
        if isinstance(value, dict):
            return {k: [str(v)] if isinstance(v, (str, int)) else [str(i) for i in v] for k, v in value.items()}
        return value

    @field_validator("timezone")
    @classmethod
    def _valid_zone(cls, value: str) -> str:
        ZoneInfo(value)
        return value

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


class RouteConfig(_Model):
    """One OpenAI-compatible endpoint and model."""

    base_url: str
    model: str
    api_key_env: str = ""
    timeout_seconds: float = 120.0
    vision: bool = False
    # Extra request fields passed through unchanged (reasoning_effort, chat_template_kwargs, ...).
    params: dict[str, object] = Field(default_factory=dict)

    @property
    def api_key(self) -> str:
        return os.environ.get(self.api_key_env, "") if self.api_key_env else ""


Task = Literal["chat", "fast", "memory", "guardian"]


class ModelsConfig(_Model):
    routes: dict[str, RouteConfig]
    # Ordered fallbacks per task. Unset tasks fall back to ``chat``.
    tasks: dict[Task, list[str]]

    @model_validator(mode="after")
    def _check(self) -> ModelsConfig:
        if "chat" not in self.tasks or not self.tasks["chat"]:
            raise ValueError("[models.tasks] must define chat")
        for task, names in self.tasks.items():
            for name in names:
                if name not in self.routes:
                    raise ValueError(f"[models.tasks].{task} names unknown route {name!r}")
        return self

    def chain(self, task: Task) -> list[RouteConfig]:
        return [self.routes[name] for name in self.tasks.get(task) or self.tasks["chat"]]


class EmbedderConfig(_Model):
    base_url: str
    model: str
    dims: int
    api_key_env: str = ""

    @property
    def api_key(self) -> str:
        return os.environ.get(self.api_key_env, "") if self.api_key_env else ""


class MemoryConfig(_Model):
    embedder: EmbedderConfig
    recall_limit: int = Field(default=6, ge=0, le=30)
    min_score: float = Field(default=0.3, ge=0, le=1)


class ConversationConfig(_Model):
    history_messages: int = Field(default=40, ge=4, le=400)
    max_tool_steps: int = Field(default=8, ge=1, le=32)
    debounce_seconds: float = Field(default=2.0, ge=0, le=30)


def _clock(value: str) -> time:
    hours, minutes = value.split(":")
    return time(int(hours), int(minutes))


class MindConfig(_Model):
    enabled: bool = True
    reflection_minutes: int = Field(default=120, ge=10)
    quiet_hours: str = "23:00-08:00"
    max_daily_outreach: int = Field(default=3, ge=0, le=24)
    outreach_cooldown_minutes: int = Field(default=180, ge=0)
    # Where proactive messages go when the desktop is not connected.
    notify_platform: str = "telegram"

    @field_validator("quiet_hours")
    @classmethod
    def _valid_hours(cls, value: str) -> str:
        if value:
            start, end = value.split("-")
            _clock(start), _clock(end)
        return value

    def is_quiet(self, now: time) -> bool:
        if not self.quiet_hours:
            return False
        start, end = (_clock(part) for part in self.quiet_hours.split("-"))
        return start <= now < end if start <= end else now >= start or now < end


class ToolsConfig(_Model):
    web: bool = True
    weather: bool = True
    default_location: str = ""


class SandboxConfig(_Model):
    enabled: bool = False
    podman: str = "podman"
    image: str = "docker.io/library/python:3.12-slim"
    workspace: str = "data/workspace"
    network: bool = False
    timeout_seconds: int = Field(default=120, ge=5, le=3600)
    memory: str = "1g"
    cpus: float = 1.0


class DesktopConfig(_Model):
    host: str = "127.0.0.1"
    port: int = Field(default=41321, ge=0, le=65535)
    # Godot 4 editor binary, and an optional GLB or VRM avatar file.
    godot: str = "godot"
    avatar: str = ""


class PlatformsConfig(_Model):
    enabled: list[str] = Field(default_factory=list)
    # Platforms where politically sensitive topics are refused before the model runs.
    restricted: list[str] = Field(default_factory=lambda: ["qq", "wecom", "dingtalk", "lark"])
    # Platforms whose outgoing replies get a model review before delivery.
    reviewed: list[str] = Field(default_factory=lambda: ["qq"])


class Config(_Model):
    home: Path
    owner: OwnerConfig = Field(default_factory=OwnerConfig)
    persona: str = "angela"
    models: ModelsConfig
    memory: MemoryConfig
    conversation: ConversationConfig = Field(default_factory=ConversationConfig)
    mind: MindConfig = Field(default_factory=MindConfig)
    tools: ToolsConfig = Field(default_factory=ToolsConfig)
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)
    desktop: DesktopConfig = Field(default_factory=DesktopConfig)
    platforms: PlatformsConfig = Field(default_factory=PlatformsConfig)

    @property
    def data_dir(self) -> Path:
        return self.home / "data"

    def path(self, value: str) -> Path:
        candidate = Path(value).expanduser()
        return candidate if candidate.is_absolute() else self.home / candidate


def load_env_file(path: Path) -> None:
    """Load KEY=VALUE lines without overriding variables already set."""

    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.removeprefix("export ").partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        os.environ.setdefault(key.strip(), value)


def default_home() -> Path:
    if configured := os.environ.get("ANGELA_HOME"):
        return Path(configured).expanduser().resolve()
    return Path.cwd().resolve()


def load_config(home: Path | None = None) -> Config:
    home = (home or default_home()).resolve()
    load_env_file(home / ".env")
    path = home / "config.toml"
    if not path.is_file():
        raise FileNotFoundError(f"{path} not found; copy config.example.toml to config.toml")
    with path.open("rb") as handle:
        data = tomllib.load(handle)
    return Config(home=home, **data)
