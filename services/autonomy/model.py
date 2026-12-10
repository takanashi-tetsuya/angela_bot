"""Closed data contracts at the boundary between desktop decisions and the renderer."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


ACTIONS = ("idle", "walk", "observe", "sit", "stretch", "rest")
ATTENTION = ("self", "user", "room", "desktop")


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)

    action: Literal["idle", "walk", "observe", "sit", "stretch", "rest"]
    goal: str = Field(min_length=1, max_length=120)
    attention: Literal["self", "user", "room", "desktop"]
    reason: str = Field(min_length=1, max_length=180)
    priority: int = Field(ge=0, le=100)
    duration: float = Field(ge=1, le=180)
    interruptible: bool
    speak: bool
    next_evaluation: float = Field(ge=5, le=3600)

    @field_validator("goal", "reason")
    @classmethod
    def plain_text(cls, value):
        if not value.strip() or not value.isprintable():
            raise ValueError("Expected a short, printable description")
        return value


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    enabled: bool = True
    silent: bool = False
    remember_screen_activity: bool = False
    busy: bool = False
    quiet_enabled: bool = True
    quiet_start: int = Field(default=1320, ge=0, le=1439)
    quiet_end: int = Field(default=480, ge=0, le=1439)
    speech_interval_minutes: int = Field(default=45, ge=5, le=1440)
    daily_llm_budget: int = Field(default=60, ge=0, le=240)
