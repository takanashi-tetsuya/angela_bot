"""Render a repeatable voice audition without starting the desktop or the chatbot."""

import argparse
import asyncio
from io import BytesIO
from pathlib import Path
import sys
import wave

from . import desktop_audio, qwen, stellar


def _save(path: Path, wav: bytes) -> None:
    with wave.open(BytesIO(wav)) as audio:
        rate, frames = audio.getframerate(), audio.getnframes()
    with path.open("xb") as stream:
        stream.write(wav)
    print(f"{path}  ({rate} Hz, {frames / rate:.2f} s)")


async def render(options: argparse.Namespace) -> None:
    if options.voice is None:
        aliases = {"qwen-custom": "custom", "qwen-luna": "luna", "qwen-luna-trained": "trained",
                   "qwen-luna-direct": "direct"}
        if options.source_output or options.from_wav or options.index_rate is not None:
            options.voice = "luna"
        else:
            backend = desktop_audio.synthesis_backend()
            options.voice = aliases.get(backend, backend)
    if (options.text is None) == (options.from_wav is None):
        raise ValueError("Provide either one line of text or --from-wav")
    if options.from_wav and (options.voice != "luna" or options.source_output):
        raise ValueError("--from-wav takes --voice luna and a single --output")
    if options.source_output and options.voice != "luna":
        raise ValueError("--source-output requires --voice luna")
    if options.index_rate is not None and (options.voice != "luna" or not 0 <= options.index_rate <= 1):
        raise ValueError("--index-rate requires --voice luna and a value in 0..1")
    paths = [p.resolve() for p in (options.output, options.source_output) if p is not None]
    if len(set(paths)) != len(paths):
        raise ValueError("Use distinct files for source and converted audio")
    for path in paths:
        if path.exists() or not path.parent.is_dir():
            raise ValueError(f"Choose an unused filename in an existing directory: {path}")
    if options.from_wav:
        # Bound reads before the RVC adapter checks sample format and duration.
        if options.from_wav.stat().st_size > 120 * 96000 * 2 + 4096:
            raise ValueError("Source WAV exceeds the 120-second segment limit")
        source = options.from_wav.read_bytes()
    elif options.voice == "system":
        if options.seed is not None:
            raise ValueError("System voices do not accept a generation seed")
        source = await desktop_audio.synthesize_segment(options.text, japanese=options.language == "ja", backend="system")
    else:
        speaker = {"speaker_embedding": qwen.trained_luna_speaker()} if options.voice == "trained" else {}
        synthesize = {"custom": qwen.synthesize_custom, "direct": qwen.synthesize_luna_direct,
                      "stellar": stellar.synthesize}.get(options.voice, qwen.synthesize)
        seed = options.seed
        if seed is None and options.voice != "stellar":
            seed = qwen.LUNA_REFERENCE_SEED
        source = await synthesize(options.text, language=options.language, emotion=options.emotion,
                                  intensity=options.intensity, seed=seed, **speaker)
    audio = source
    if options.voice == "luna":
        from .rvc import INDEX_RATE, convert

        audio = await convert(source, index_rate=INDEX_RATE if options.index_rate is None else options.index_rate)
    _save(options.output, audio)
    if options.source_output:
        _save(options.source_output, source)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("text", nargs="?", help="single spoken utterance")
    parser.add_argument("--from-wav", type=Path, help="convert an existing Qwen WAV for an exact A/B comparison")
    parser.add_argument("--voice", choices=("luna", "qwen", "custom", "trained", "direct", "stellar", "system"))
    parser.add_argument("--language", choices=qwen.LANGUAGES, default="ja")
    parser.add_argument("--emotion", choices=sorted(set(qwen.STYLES) | set(stellar.EMOTIONS)), default="neutral")
    parser.add_argument("--intensity", type=float, default=0.75)
    parser.add_argument("--seed", type=int, help="override the selected style’s calibrated seed")
    parser.add_argument("--index-rate", type=float, help="override the Luna baseline retrieval mix (0..1)")
    parser.add_argument("--output", type=Path, required=True, help="new PCM WAV file")
    parser.add_argument("--source-output", type=Path, help="also keep the exact Qwen input to Luna")
    try:
        asyncio.run(render(parser.parse_args()))
    except (OSError, ValueError, RuntimeError, EOFError, wave.Error, desktop_audio.SynthesisError) as exc:
        print(f"Voice preview failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
