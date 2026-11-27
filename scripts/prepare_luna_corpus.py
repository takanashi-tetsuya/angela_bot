"""Render paired Japanese performances for training and evaluating the Luna emotion adapter.

Run from the project root with .venv/bin/python -m scripts.prepare_luna_corpus.
All audio stays under the private local_assets tree.
"""
import asyncio
import fcntl
import hashlib
import io
import json
from pathlib import Path
import tempfile
import wave

from packages.protocol.contracts.paths import application_home
from services.voice import qwen, rvc


# A sentence and its seed belong to exactly one split. Each is rendered with
# every condition so text and random seed cannot predict the emotion label.
SENTENCES = {
    "train": [("01b", 16611, "風が止んだら、外に出ましょう。"),
              ("02", 15612, "私の話を聞いて。"), ("03", 15613, "もう一度見てみよう。")],
    "validation": [("01b", 16614, "私はここで待っているわ。")],
    "test": [("01", 15615, "私の声、届いてる？"), ("02", 15616, "その箱を開けて。")],
}
EMOTIONS = ("neutral", "happy", "sad", "angry", "surprised")


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def json_bytes(value: dict) -> bytes:
    return (json.dumps(value, ensure_ascii=False) + "\n").encode()


def publish(path: Path, data: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        stream.write(data)
    Path(stream.name).replace(path)


async def render(directory: Path, spec: dict, converter: rvc.LunaSession) -> dict:
    target, source = directory / spec["audio"], directory / spec["source"]
    metadata = target.with_suffix(".json")
    if metadata.exists():
        record = json.loads(metadata.read_text(encoding="utf-8"))
        if (all(record.get(k) == v for k, v in spec.items())
                and record["sha256"] == digest(target.read_bytes())
                and record["source_sha256"] == digest(source.read_bytes())):
            return record
        raise ValueError(f"Existing sample differs from the requested data: {metadata}")

    original = await qwen.synthesize(spec["text"], language="ja", emotion=spec["emotion"],
                                     intensity=spec["intensity"], seed=spec["seed"])
    converted = await converter.convert(original)
    with wave.open(io.BytesIO(converted)) as wav:
        seconds = wav.getnframes() / wav.getframerate()
    record = dict(spec, sha256=digest(converted), source_sha256=digest(original), seconds=seconds)
    publish(source, original)
    publish(target, converted)
    publish(metadata, json_bytes(record))
    print(f"{target.name}  {seconds:.2f}s", flush=True)
    return record


async def build(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (directory / ".build.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        rows = []
        converter = rvc.LunaSession()
        try:
            for split, sentences in SENTENCES.items():
                for sentence_id, seed, text in sentences:
                    for emotion in EMOTIONS:
                        name = f"{split}-{sentence_id}-{emotion}"
                        spec = dict(split=split, text=text, seed=seed, language="ja",
                                    intensity=1.0, emotion=emotion, audio=name + ".wav",
                                    source=name + ".qwen.wav")
                        rows.append(await render(directory, spec, converter))
            publish(directory / "manifest.jsonl", b"".join(map(json_bytes, rows)))
        finally:
            await converter.close()


if __name__ == "__main__":
    asyncio.run(build(application_home() / "local_assets/voice/corpus/emotion-ja-v1"))
