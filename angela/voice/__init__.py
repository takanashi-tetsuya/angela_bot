"""Speech: one synthesis interface (Stellar or qwen_tts) and optional whisper.cpp recognition."""
from .asr import Recognizer, build_recognizer
from .audio import Clip, prepare_clip, speech_clauses
from .engines import SpeechEngine, SpeechError, build_engine

__all__ = ["Clip", "Recognizer", "SpeechEngine", "SpeechError", "build_engine", "build_recognizer",
           "prepare_clip", "speech_clauses"]
