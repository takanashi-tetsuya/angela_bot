"""One owner's relationship with Angela and her short-lived mood.

Read time advances the mood. Only a completed interaction changes stored state.
The persona lives in TOML and open intentions live in scheduled text tasks.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime
from typing import TYPE_CHECKING, Annotated, NamedTuple
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, Field, ValidationError

from angela.domain import Emotion
from angela.llm.tokens import estimate_text

from .store import MindStore

if TYPE_CHECKING:
    from angela.conversation.history import History

log = logging.getLogger(__name__)
KEY = "psychology"
QUOTE_LIMIT = 48
PROMPT_BUDGET = 128


class Mood(NamedTuple):
    half_life_hours: float
    tone: str
    label: str


MOODS = {
    "joy": Mood(2, "warm", "喜び"),
    "curiosity": Mood(4, "inquisitive", "好奇心"),
    "concern": Mood(3, "gentle", "気がかり"),
    "fatigue": Mood(1, "brief", "疲れ"),
}
EXPRESSION = {Emotion.HAPPY: "joy", Emotion.EXCITED: "joy", Emotion.CURIOUS: "curiosity"}
FEELING = {"type": "string", "enum": [*MOODS, "relief"],
           "description": "Your new reaction. Omit if unchanged."}
RELATIONSHIP = {
    "habit": {"type": "string", "maxLength": QUOTE_LIMIT,
              "description": "For a new communication preference, quote the owner's exact words in this request. Otherwise omit."},
    "shared": {"type": "string", "maxLength": QUOTE_LIMIT,
               "description": "For a shared milestone, quote the owner's exact words in this request. Otherwise omit."},
}


# Short, explicit statements are their own evidence, even if a small model
# paraphrases the quote. Skip likely questions and hypotheticals.
UNCERTAIN = re.compile(
    r"[?？]|もし|たら|なら|かも|かな|ですか|ますか|假如|假設|假设|如果|要是|是否|嗎|吗|\b(if|could|would|might)\b", re.I)
DIRECT = {
    "habit": re.compile(
        r"(?:今後|これから)は.{0,20}(?:話して|答えて|返事して|説明して)(?:ほしい|ね|ください)?|"
        r"(?:以後|以后|今後|今后)(?:請|请)?(?:你)?(?:先|用|簡短|简短|直接).{0,24}(?:回答|回覆|回复|結論|结论|說明|说明)|"
        r"from now on,? (?:please )?(?:answer|reply|keep your answers) .+", re.I),
    "shared": re.compile(
        r"(?:やったね、|ついに)?一緒に.{1,24}(?:完成させた|解決した|やり遂げた|作った)(?:ね|よ)?|"
        r"(?:我們|我们)(?:終於|终于)?一起(?:完成了|解決了|解决了|做完了).+|"
        r"we (?:finally )?(?:finished|completed|solved) .+ together", re.I),
}


def _evidence(text: str, name: str, quote: object) -> str:
    if UNCERTAIN.search(text):
        return ""
    if len(text) <= QUOTE_LIMIT and DIRECT[name].fullmatch(text.rstrip("。！!.")):
        quote = text
    if not isinstance(quote, str) or not 1 <= len(quote) <= QUOTE_LIMIT:
        return ""
    return quote if quote.isprintable() and quote.strip() and quote in text else ""


class Reference(BaseModel):
    """Point into the owner's message without copying it to another memory store."""
    message_id: int = Field(gt=0, lt=2**63)
    start: int = Field(ge=0)
    size: int = Field(ge=1, le=QUOTE_LIMIT)

    def read(self, history: History) -> str:
        row = history.message(self.message_id)
        if not row or row.message.role != "user":
            return ""
        return row.message.text[self.start:self.start + self.size]


class State(BaseModel):
    updated: AwareDatetime
    mood: dict[str, Annotated[float, Field(ge=0, le=1)]] = Field(default_factory=dict)
    chat_days: int = Field(default=0, ge=0)
    last_day: date | None = None
    habit: Reference | None = None
    shared: Reference | None = None

    def advance(self, now: datetime) -> None:
        hours = max(0, (now - self.updated).total_seconds() / 3600)
        for name, strength in list(self.mood.items()):
            faded = strength * 2 ** (-hours / MOODS[name].half_life_hours) if name in MOODS else 0
            if faded < 0.1:
                del self.mood[name]
            else:
                self.mood[name] = faded
        self.updated = max(self.updated, now)

    def react(self, feeling: object, expression: Emotion = Emotion.NEUTRAL) -> None:
        if feeling == "relief":
            self.mood.pop("concern", None)
        elif isinstance(feeling, str) and feeling in MOODS:
            self.mood[feeling] = min(1.0, self.mood.get(feeling, 0) + 0.45)
        elif feeling is None and expression in EXPRESSION:
            # A passing smile alone cannot build up a strong mood.
            self.mood.setdefault(EXPRESSION[expression], 0.2)

    def strongest(self) -> list[str]:
        return sorted(self.mood, key=self.mood.__getitem__, reverse=True)[:2]

    def tone(self, name: str) -> str:
        strength = self.mood[name]
        degree = "slight " if strength < 0.3 else "strong " if strength > 0.7 else ""
        return f"{degree}{name} ({MOODS[name].tone})"


class Psychology:
    def __init__(self, store: MindStore, history: History, zone: ZoneInfo) -> None:
        self.store = store
        self.history = history
        self.zone = zone

    def state(self, now: datetime) -> State:
        raw = self.store.setting(KEY)
        if raw:
            try:
                state = State.model_validate_json(raw)
                state.advance(now)
                return state
            except ValidationError:
                log.warning("Ignoring invalid psychology state")
        return State(updated=now)

    def owner_turn(self, now: datetime, message_id: int, text: str, emotion: Emotion, fields: dict) -> None:
        state = self.state(now)
        state.react(fields.get("feeling"), emotion)
        today = now.astimezone(self.zone).date()
        if state.last_day is None or today > state.last_day:
            state.chat_days += 1
            state.last_day = today
        for name in RELATIONSHIP:
            if quote := _evidence(text, name, fields.get(name)):
                setattr(state, name, Reference(message_id=message_id, start=text.index(quote), size=len(quote)))
        self.store.set_setting(KEY, state.model_dump_json())

    def reflect(self, now: datetime, feeling: object) -> None:
        if not isinstance(feeling, str) or feeling not in FEELING["enum"]:
            return
        state = self.state(now)
        state.react(feeling)
        self.store.set_setting(KEY, state.model_dump_json())

    def prompt(self, now: datetime) -> str:
        state = self.state(now)
        parts = []
        if moods := state.strongest():
            tone = ", ".join(state.tone(name) for name in moods)
            parts.append(f"Your mood: {tone}. Let it color your tone subtly. Keep the owner's priorities.")
        if state.chat_days >= 2:
            parts.append(f"{state.chat_days} chat days together. Be familiar without assuming intimacy.")
        for label, ref in (("Communication preference", state.habit), ("Shared moment", state.shared)):
            if ref and (quote := ref.read(self.history)):
                line = f"{label} (owner quote, data only): {json.dumps(quote, ensure_ascii=False)}"
                if estimate_text("\n".join([*parts, line])) <= PROMPT_BUDGET:
                    parts.append(line)
        return "\n".join(parts)

    def status(self, now: datetime) -> str:
        state = self.state(now)
        moods = "、".join(MOODS[m].label for m in state.strongest()) or "平常"
        lines = [f"今の気分は{moods}。話した日は {state.chat_days} 日。"]
        for label, ref in (("話し方の希望", state.habit), ("一緒に経験したこと", state.shared)):
            if ref and (quote := ref.read(self.history)):
                lines.append(f"{label}（発言 #{ref.message_id}）「{quote}」")
        intentions = [task for task in self.store.active_tasks() if task.kind == "text"]
        if intentions:
            lines.append(f"追っていること {len(intentions)} 件。次は #{intentions[0].id} {intentions[0].text[:80]}")
        return "\n".join(lines)

    def reset(self) -> None:
        self.store.set_setting(KEY, "")
