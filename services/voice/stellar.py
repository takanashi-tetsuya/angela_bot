"""Compatibility entry point for the Stellar speech plugin."""
from packages.plugins.voice import EMOTIONS, generation_style
from packages.protocol.contracts.voice import SpeechRequest
from services.core.plugin_manager import load_voice


def model_dir():
    return load_voice().root


async def synthesize(text: str, *, language="ja", emotion="neutral", intensity=0.75, seed=None) -> bytes:
    return await load_voice().synthesize(SpeechRequest(text, language, emotion, intensity, seed))
