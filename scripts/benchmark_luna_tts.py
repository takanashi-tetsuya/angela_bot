"""Compare direct emotional Qwen speech with the desktop's cold and warm Luna RVC paths.

Run with python -m scripts.benchmark_luna_tts OUTPUT. Uses local weights and
virtual waveforms only. Timings stop when PCM and the mouth envelope are ready
for playback, before networking, the audio device or the chatbot.
"""
import argparse
import asyncio
from datetime import datetime, timezone
import hashlib
from io import BytesIO
import json
from math import gcd
from pathlib import Path
from statistics import median
import subprocess
from time import perf_counter
from unicodedata import normalize
import wave

import numpy as np
from scipy.signal import resample_poly

from packages.protocol.contracts.paths import application_home
from services.voice import desktop_audio, qwen, rvc
from services.voice.settings import option


MODES = ("cold-rvc", "warm-rvc", "direct")
EMOTIONS = ("neutral", "happy", "sad")
HELD_OUT_TEXT = "今日はここで、少し休みましょう。"


def gpu_status():
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total,memory.used,utilization.gpu", "--format=csv,nounits"],
            capture_output=True, text=True, timeout=3, check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.strip()


def wav_pcm(data):
    with wave.open(BytesIO(data)) as stream:
        return stream.getframerate(), np.frombuffer(stream.readframes(stream.getnframes()), dtype="<i2")


def warmup_sound():
    t = np.arange(16000) / 16000
    sound = (1000 * np.sin(2 * np.pi * 190 * t)).astype("<i2")
    output = BytesIO()
    with wave.open(output, "wb") as stream:
        stream.setparams((1, 2, 16000, len(t), "NONE", ""))
        stream.writeframes(sound.tobytes())
    return output.getvalue()


def save_metrics(folder, report):
    tmp = folder / "results.tmp"
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
    tmp.replace(folder / "results.json")


def artifacts():
    directory = application_home() / "local_assets/voice/luna-emotion-v1"
    return {
        "direct_vectors_sha256": {file.name: hashlib.sha256(file.read_bytes()).hexdigest()
                                  for file in sorted(directory.glob("*.bin"))},
        "rvc_sha256": {key: spec[2] for key, spec in rvc.LUNA_FILES.items()},
        "rvc_index_rate": rvc.INDEX_RATE,
    }


async def render(folder, text, mode, emotion, intensity, seed, repeat, session):
    args = dict(language="ja", emotion=emotion, intensity=intensity, seed=seed)
    started = perf_counter()
    if mode == "direct":
        output = await qwen.synthesize_luna_direct(text, **args)
        source = None
        after_qwen = perf_counter()
    else:
        source = await qwen.synthesize(text, **args)
        after_qwen = perf_counter()
        output = await session.convert(source) if session else await rvc.convert(source)
    ready_wav = perf_counter()
    rate, playable, mouth = desktop_audio.playback_data(output)
    elapsed = perf_counter() - started
    playable_seconds = len(playable) / (2 * rate)
    raw_rate, samples = wav_pcm(output)
    if max(mouth) <= .015 or max(np.abs(samples.astype("int32"))) < 128:
        raise ValueError(f"No sustained audible output in {mode}/{emotion}")
    clip = f"{repeat:02d}-{mode}-{emotion}"
    path = folder / (clip + ".wav")
    path.write_bytes(output)
    row = {
        "file": path.name, "mode": mode, "emotion": emotion, "repeat": repeat,
        "sha256": hashlib.sha256(output).hexdigest(), "sample_rate": raw_rate,
        "duration_s": len(samples) / raw_rate, "playable_s": playable_seconds,
        "qwen_s": after_qwen - started, "rvc_s": ready_wav - after_qwen if source else None,
        "ready_s": elapsed, "rtf_playable": elapsed / playable_seconds,
        "clipped_samples": int(np.count_nonzero((samples == 32767) | (samples == -32768))),
    }
    if source and mode == "cold-rvc":
        source_rate, source_pcm, _ = desktop_audio.playback_data(source)
        row["source_playable_s"] = len(source_pcm) / (2 * source_rate)
        row["source_qwen_rtf"] = row["qwen_s"] / row["source_playable_s"]
        (folder / (clip + ".source.wav")).write_bytes(source)
        row["source_file"] = clip + ".source.wav"
    return row


async def verify(folder, rows, expected):
    from services.voice.asr import recognize_pcm

    def normalized(text):
        return "".join(c for c in normalize("NFKC", text) if c.isalnum())

    transcripts = {}
    for row in rows:
        for field in ("file", "source_file"):
            if field not in row:
                continue
            data = (folder / row[field]).read_bytes()
            digest = hashlib.sha256(data).digest()
            if digest not in transcripts:
                rate, samples = wav_pcm(data)
                divisor = gcd(16000, rate)
                converted = resample_poly(samples.astype(float), 16000 // divisor, rate // divisor)
                pcm = converted.round().clip(-32768, 32767).astype("<i2").tobytes()
                transcripts[digest] = await recognize_pcm(pcm, "ja", preview=False)
            row[field + "_asr"] = transcripts[digest]
            row[field + "_asr_matches"] = normalized(transcripts[digest]) == normalized(expected)


async def run(args):
    if not 1 <= args.repeats <= 20 or not 0 <= args.intensity <= 1 or not args.text.strip():
        raise ValueError("Invalid repeat count, intensity or text")
    args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
    report = {
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "text": args.text, "seed": args.seed, "intensity": args.intensity, "device": option("qwen_device", "ANGELA_QWEN_DEVICE", "cpu"),
        "scope": "Monotonic wall time from native Qwen request through playback-ready PCM and mouth envelope. "
                 "Fresh Qwen process per phrase. Fresh RVC process per cold-rvc phrase. Warm-rvc keeps its worker resident "
                 "also during Qwen synthesis. OS caches are not flushed. Each repetition uses the same seed.",
        "models": artifacts(), "blocks": [], "samples": [],
    }
    for repeat in range(1, args.repeats + 1):
        order = args.modes if repeat % 2 else reversed(args.modes)
        for mode in order:
            session = rvc.LunaSession() if mode == "warm-rvc" else None
            block = {"repeat": repeat, "mode": mode, "gpu_before": gpu_status()}
            try:
                if session:
                    start = perf_counter()
                    await session.convert(warmup_sound())
                    block["warmup_including_discarded_conversion_s"] = perf_counter() - start
                for emotion in EMOTIONS:
                    row = await render(args.output, args.text, mode, emotion, args.intensity, args.seed, repeat, session)
                    report["samples"].append(row)
                    print(f"{repeat} {mode} {emotion} ready={row['ready_s']:.3f}s audio={row['playable_s']:.3f}s", flush=True)
                    save_metrics(args.output, report)
            finally:
                if session:
                    await session.close()
            block["gpu_after"] = gpu_status()
            report["blocks"].append(block)
    report["summary"] = {}
    for mode in args.modes:
        rows = [row for row in report["samples"] if row["mode"] == mode]
        report["summary"][mode] = {key: median(row[key] for row in rows) for key in ("ready_s", "rtf_playable", "playable_s", "qwen_s")}
        if mode != "direct":
            report["summary"][mode]["rvc_s"] = median(row["rvc_s"] for row in rows)
    save_metrics(args.output, report)
    if args.asr:
        await verify(args.output, report["samples"], args.text)
        save_metrics(args.output, report)
    print(json.dumps(report["summary"], indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="new private directory for WAV files and results.json")
    parser.add_argument("--text", default=HELD_OUT_TEXT)
    parser.add_argument("--modes", choices=MODES, nargs="+", default=MODES)
    parser.add_argument("--repeats", type=int, default=2)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--intensity", type=float, default=0.75)
    parser.add_argument("--asr", action=argparse.BooleanOptionalAction, default=True, help="verify text offline after all timings")
    asyncio.run(run(parser.parse_args()))
