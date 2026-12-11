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
            return {k.replace("-", "_"): [str(i).strip() for i in ([v] if isinstance(v, (str, int)) else v)
                                           if str(i).strip()] for k, v in value.items()}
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
    # The context size the server was started with (llama-server -c). Prompts are kept under it.
    context_window: int = Field(default=32768, ge=2048, le=2_000_000)
    # Optional exact token counting, e.g. llama-server's http://127.0.0.1:8080/tokenize.
    # Without it Angela estimates with a margin and calibrates from the usage the server reports.
    tokenize_url: str = ""
    # The answer's limit: kept free in the window and sent with every request, so the two always agree.
    max_output_tokens: int = Field(default=4096, ge=256, le=200_000)
    # The request field that carries that limit. OpenAI's reasoning models only take max_completion_tokens.
    output_tokens_param: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"
    # Extra request fields passed through unchanged (reasoning_effort, chat_template_kwargs, ...).
    params: dict[str, object] = Field(default_factory=dict)

    @field_validator("params")
    @classmethod
    def _no_token_limit(cls, value: dict[str, object]) -> dict[str, object]:
        clash = sorted({"max_tokens", "max_completion_tokens"} & value.keys())
        if clash:
            raise ValueError(f"set the answer limit with max_output_tokens, not params.{clash[0]}, so the context "
                             "check and the request use the same number")
        return value

    @property
    def api_key(self) -> str:
        return os.environ.get(self.api_key_env, "") if self.api_key_env else ""


Task = Literal["chat", "fast", "memory", "guardian", "vision"]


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
        routes = [self.routes[name] for name in self.tasks.get(task) or self.tasks["chat"]]
        # Images only go to routes that declare they can read them.
        return [route for route in routes if route.vision] if task == "vision" else routes


class EmbedderConfig(_Model):
    base_url: str
    model: str
    dims: int
    api_key_env: str = ""

    @property
    def api_key(self) -> str:
        return os.environ.get(self.api_key_env, "") if self.api_key_env else ""


class Library(_Model):
    path: str = Field(min_length=1)


class MemoryConfig(_Model):
    libraries: dict[str, Library] = Field(default_factory=dict)
    embedder: EmbedderConfig
    recall_limit: int = Field(default=6, ge=0, le=30)
    min_score: float = Field(default=0.3, ge=0, le=1)
    # Before each turn the fast model writes up to three searches from the recent conversation.
    plan_recall: bool = True
    # The owner's words are written to Mem0 in batches of this many, or after this many seconds.
    batch_size: int = Field(default=6, ge=1, le=50)
    batch_seconds: float = Field(default=90.0, ge=0, le=3600)


class ConversationConfig(_Model):
    max_tool_steps: int = Field(default=8, ge=1, le=32)
    debounce_seconds: float = Field(default=2.0, ge=0, le=30)
    # Fold older conversation into a summary when the prompt passes this share of the context window.
    compact_at: float = Field(default=0.7, ge=0.3, le=0.95)
    # Messages always kept word for word, however full the context is.
    keep_recent_messages: int = Field(default=12, ge=2, le=200)
    # Recent turns whose tool calls and results are shown again in the next prompts.
    tool_trace_turns: int = Field(default=3, ge=0, le=20)
    # Token budget for the working notes injected into every prompt.
    notes_tokens: int = Field(default=1500, ge=0, le=20000)
    # An owner turn cut off by a restart continues by itself when it started less than this long ago.
    resume_minutes: int = Field(default=30, ge=0, le=1440)


def _clock(value: str) -> time:
    hours, minutes = value.split(":")
    return time(int(hours), int(minutes))


class MindConfig(_Model):
    enabled: bool = True
    psychology: bool = True
    # Reflect at least this often, and also once the owner has been quiet for idle_minutes after talking.
    reflection_minutes: int = Field(default=120, ge=10)
    idle_minutes: int = Field(default=20, ge=0, le=1440)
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
    # Godot 4 editor binary, and an optional avatar: the Angela PMX, a GLB or a VRM file.
    godot: str = "godot"
    avatar: str = ""
    # On KDE Plasma Wayland: a borderless, click-through overlay that stays on top
    # and can walk along the desktop. Elsewhere, or when it cannot start, a normal window.
    overlay: bool = True
    # Follow the pointer across the whole screen (KDE overlay only).
    screen_gaze: bool = True
    # Take a short walk now and then while idle: a random wait in [min, max] minutes. [] turns it off.
    wander_minutes: list[float] = Field(default_factory=lambda: [4.0, 12.0])

    @field_validator("wander_minutes")
    @classmethod
    def _valid_wander(cls, value: list[float]) -> list[float]:
        if value and (len(value) != 2 or not 0.5 <= value[0] <= value[1] <= 240):
            raise ValueError("wander_minutes must be [] or [min, max] with 0.5 <= min <= max <= 240")
        return value


class VoiceConfig(_Model):
    """Spoken replies on the desktop, and optional microphone input."""

    # "stellar" (the local emotion voice pack), "qwen" (the qwen_tts command) or "off".
    engine: Literal["off", "stellar", "qwen"] = "off"
    stellar_dir: str = "assets/voice/stellar"
    qwen_binary: str = "assets/voice/qwen3-tts/qwen_tts"
    # Directory of the engine's presets; empty means the binary's own directory.
    qwen_assets: str = ""
    qwen_model: str = "assets/voice/qwen3-tts/qwen3-tts-0.6b"
    # Optional speaker embedding or a directory of learned emotion vectors.
    qwen_speaker: str = ""
    qwen_resident: bool = True
    # Set for a fine-tuned CustomVoice model that should use only the speaker embedding.
    qwen_xvector_only: bool = False
    qwen_device: Literal["cpu", "cuda"] = "cpu"
    # Microphone input on the desktop, recognized locally with whisper.cpp.
    microphone: bool = False
    whisper_binary: str = "whisper-cli"
    whisper_model: str = "assets/models/whisper/ggml-small-q5_1.bin"
    # A smaller model for the live captions while you speak; empty uses whisper_model.
    whisper_preview_model: str = "assets/models/whisper/ggml-tiny-q5_1.bin"

    @property
    def resident_qwen(self) -> bool:
        return (self.engine == "qwen" and self.qwen_resident and self.qwen_device == "cpu"
                and self.qwen_binary == "assets/voice/qwen3-tts/qwen_tts"
                and self.qwen_model == "assets/voice/qwen3-tts/qwen3-tts-0.6b"
                and not self.qwen_xvector_only and not self.qwen_speaker.lower().endswith(".qvoice"))


class LoggingConfig(_Model):
    api_requests: bool = False


class PerceptionConfig(_Model):
    """Optional screen awareness. Screenshots go only to routes with ``vision = true``."""

    enabled: bool = False
    # Capture command with {output} for the PNG path. Empty tries spectacle (KDE), then grim.
    capture: list[str] = Field(default_factory=list)
    # Glance at the screen every N minutes and keep a one-line note; 0 means only when asked.
    watch_minutes: int = Field(default=0, ge=0, le=1440)
    max_width: int = Field(default=1280, ge=320, le=3840)


class PlatformsConfig(_Model):
    enabled: list[str] = Field(default_factory=list)
    # Platforms where politically sensitive topics are refused before the model runs.
    restricted: list[str] = Field(default_factory=lambda: ["qq", "wecom", "dingtalk", "lark"])
    # Platforms whose outgoing replies get a model review before delivery.
    reviewed: list[str] = Field(default_factory=lambda: ["qq"])

    @field_validator("enabled", "restricted", "reviewed")
    @classmethod
    def _canonical(cls, names: list[str]) -> list[str]:
        return list(dict.fromkeys(name.replace("-", "_") for name in names))


class Config(_Model):
    home: Path
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    owner: OwnerConfig = Field(default_factory=OwnerConfig)
    persona: str = "angela"
    models: ModelsConfig
    memory: MemoryConfig
    conversation: ConversationConfig = Field(default_factory=ConversationConfig)
    mind: MindConfig = Field(default_factory=MindConfig)
    tools: ToolsConfig = Field(default_factory=ToolsConfig)
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)
    desktop: DesktopConfig = Field(default_factory=DesktopConfig)
    voice: VoiceConfig = Field(default_factory=VoiceConfig)
    perception: PerceptionConfig = Field(default_factory=PerceptionConfig)
    platforms: PlatformsConfig = Field(default_factory=PlatformsConfig)

    @property
    def managed_models(self) -> bool:
        return (self.memory.embedder.base_url == "managed"
                or any(route.base_url == "managed" for route in self.models.routes.values()))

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
