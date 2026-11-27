"""The core hands a voice plugin one complete performance at a time."""
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class SpeechRequest:
    text: str
    language: str = "ja"
    emotion: str = "neutral"
    intensity: float = 0.75
    seed: int | None = None


class VoiceAssetError(ValueError):
    """A deployment error that can be reported to the desktop without utterance text."""


class VoicePlugin(Protocol):
    id: str

    @property
    def version(self) -> str: ...

    def status(self) -> dict: ...
    def performance(self, request: SpeechRequest) -> dict: ...
    async def synthesize(self, request: SpeechRequest) -> bytes:
        """Return mono PCM16 WAV. Cancellation must release the inference process."""
        ...
