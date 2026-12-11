"""Character records and the limited authority granted to a model proposal."""
from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from packages.protocol.contracts.presentation import AvatarEmotion


Audience = Literal["local", "shareable"]
NoteKind = Literal["hypothesis", "imagination", "question", "preference", "commitment"]
Identifier = Annotated[str, Field(min_length=1, max_length=192)]
NoteText = Annotated[str, Field(min_length=1, max_length=480)]
BACKGROUND_COMMAND_ARGUMENTS = 16
BACKGROUND_COMMAND_ARGUMENT_CHARACTERS = 256
BACKGROUND_COMMAND_DEFAULT_SECONDS = 15.0
BACKGROUND_COMMAND_MAX_SECONDS = 60.0


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)


class MindEvent(Record):
    id: Identifier
    seq: int
    producer: Identifier
    source_id: Identifier
    kind: Identifier
    at: float
    text: str
    audience: Audience
    links: list[Identifier] = Field(default_factory=list)


class FeaturePreference(Record):
    """An existing capability to explore, optionally with an imagined extension."""
    capability: Identifier
    extension: Annotated[str, Field(min_length=1, max_length=80)] | None = None

    def expression(self, label):
        if self.extension:
            title = self.extension.translate(str.maketrans("「」", "『』"))
            return f"これから作ってもらえるなら、「{title}」が欲しいわ。"
        return f"私は「{label}」をもっと試してみたいわ。"

    @field_validator("extension")
    @classmethod
    def readable_extension(cls, value):
        if value is not None and (not value.strip() or not value.isprintable()
                                  or value.strip().casefold() in {"null", "none", "n/a", "undefined", "なし", "未定"}):
            raise ValueError("Expected a short feature idea")
        return value.strip() if value is not None else None


class Reflection(Record):
    text: NoteText
    links: list[Identifier] = Field(default_factory=list, max_length=12)
    kind: NoteKind = "hypothesis"
    feature_preference: FeaturePreference | None = None
    activity: Literal["idle", "walk", "observe", "sit", "stretch", "rest"] | None = None
    emotion: AvatarEmotion = "neutral"
    audience: Audience = "local"

    @field_validator("text")
    @classmethod
    def readable(cls, value: str) -> str:
        if not value.strip() or any(not ch.isprintable() and ch not in "\n\t" for ch in value):
            raise ValueError("Empty or invalid note")
        return value.strip()

    @field_validator("links")
    @classmethod
    def distinct_sources(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("Repeated source")
        return value


class NoteDraft(Reflection):
    # Older proposals explicitly shared the note itself. New decisions address the owner separately.
    speak: bool = False
    utterance: NoteText | None = None

    @field_validator("utterance", mode="before")
    @classmethod
    def spoken_japanese(cls, value):
        if not isinstance(value, str):
            return value
        value = re.sub(r"[ \t]*[\r\n\t]+[ \t]*", " ", value).strip(" ")
        if not value:
            return None
        if not value.isprintable():
            raise ValueError("Expected a printable line addressed to the owner")
        return value


class MindNote(NoteDraft):
    id: Identifier
    at: float
    revisit_at: float


class BoardCard(Record):
    id: Identifier
    label: str
    color: str = Field(pattern=r"^#[0-9a-f]{6}$")


class BoardState(Record):
    version: int
    cards: list[BoardCard]
    last_editor: Literal["seed", "user", "angela"]
    event_id: Identifier


class MindSnapshot(Record):
    owner: Identifier
    version: int
    consumed_cursor: int
    cursor: int
    next_wake: float
    wake_paused: bool = False
    focus: str | None
    events: list[MindEvent]
    notes: list[MindNote]
    board: BoardState
    pending_events: list[Identifier] = Field(default_factory=list)
    revisit: Identifier | None = None
    open_followups: list[Identifier] = Field(default_factory=list, max_length=4)


class ActionIntent(Record):
    capability: Literal["board.reorder"] = "board.reorder"
    version: int = Field(ge=1, le=2**53)
    order: list[Identifier] = Field(min_length=2, max_length=32)


class SandboxCommandDraft(Record):
    """Optional bounded workspace command proposed during background deliberation."""
    argv: list[Annotated[str, Field(min_length=1, max_length=BACKGROUND_COMMAND_ARGUMENT_CHARACTERS)]] = Field(
        min_length=1, max_length=BACKGROUND_COMMAND_ARGUMENTS,
    )
    reason: NoteText
    timeout_seconds: float = Field(default=BACKGROUND_COMMAND_DEFAULT_SECONDS, ge=1.0, le=BACKGROUND_COMMAND_MAX_SECONDS)


class ScheduledTaskDraft(Record):
    """Optional self-authored todo creation or completion for ScheduledWork."""
    action: Literal["add", "complete"]
    goal: Annotated[str, Field(min_length=1, max_length=400)] | None = None
    interval_seconds: int = Field(default=3600, ge=300, le=604800)
    delay_seconds: int = Field(default=600, ge=0, le=604800)
    task_id: Identifier | None = None

    @model_validator(mode="after")
    def valid_task_action(self):
        if self.action == "add":
            if not self.goal or not self.goal.strip():
                raise ValueError("Adding a self-todo requires a non-empty goal")
        elif self.action == "complete":
            if not self.task_id or not self.task_id.strip():
                raise ValueError("Completing a self-todo requires a task_id")
        return self


class ResearchRequest(Record):
    action: Literal["search_web", "read_webpage", "recall_notes"]
    target: Annotated[str, Field(min_length=1, max_length=160)]


class ThoughtDraft(Record):
    note: NoteDraft | None = None
    intent: ActionIntent | None = None
    sandbox_command: SandboxCommandDraft | None = None
    scheduled_task: ScheduledTaskDraft | None = None
    board_receipt: Identifier | None = None
    revisit_after: float = Field(default=600, ge=1, le=604800)
    end_wake: bool = False
    # Revisit is a review, not a receipt of completed work. Only the currently
    # due open question/commitment may be retained for another review.
    revisit_action: Literal["close", "keep"] = "close"

    @model_validator(mode="after")
    def effect_has_origin(self):
        if (self.intent is not None or self.sandbox_command is not None or self.scheduled_task is not None) and self.note is None:
            raise ValueError("An effect requires an originating note")
        if self.end_wake and (self.intent or self.sandbox_command or self.scheduled_task or self.revisit_action == "keep"):
            raise ValueError("End the wake after any further work has been recorded")
        return self
