"""Construction and synthesis for the local Stellar speech plugin."""
from pathlib import Path

from packages.plugins.voice import EMOTIONS, StellarVoice, generation_style
from packages.protocol.contracts.paths import application_home
from packages.protocol.contracts.voice import SpeechRequest
from services.voice.settings import option


def load_voice() -> StellarVoice:
    from services.voice import run_local

    directory = option("stellar_model_dir", "ANGELA_STELLAR_MODEL_DIR", "local_assets/voice/stellar")
    return StellarVoice((application_home() / Path(directory).expanduser()).resolve(), run_process=run_local)


def model_dir():
    return load_voice().root


async def synthesize(text: str, *, language="ja", emotion="neutral", intensity=0.75, seed=None) -> bytes:
    return await load_voice().synthesize(SpeechRequest(text, language, emotion, intensity, seed))
