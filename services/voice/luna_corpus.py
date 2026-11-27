"""Render the private Japanese teacher corpus for a reproducible Luna speaker adaptation."""
import asyncio
import hashlib
import json
from pathlib import Path
import tempfile

from packages.protocol.contracts.paths import application_home
from . import qwen, rvc

# Keep whole sentences disjoint across splits. Validation selects the candidate,
# and test is reserved for the final comparison and listening.
UTTERANCES = {
    "train": [
        ("neutral", "窓の外を見て。雨が上がったわ。"),
        ("relaxed", "少し休んでから、続きを話しましょう。"),
        ("neutral", "青い箱は机の右側にあるわ。"),
        ("happy", "やったわね。よく頑張ったじゃない。"),
        ("neutral", "まずは地図を広げてみましょう。"),
        ("curious", "その音、どこから聞こえるのかしら。"),
        ("neutral", "明日の朝、駅の改札で会いましょう。"),
        ("neutral", "急がなくても大丈夫よ。"),
    ],
    "validation": [
        ("neutral", "今日は海から風が吹いているわ。"),
        ("happy", "きれいな星ね。ここからよく見えるわ。"),
    ],
    "test": [
        ("neutral", "聞こえているわ。あなたの話を聞かせて。"),
        ("curious", "あの橋を渡ると、何があるのかしら。"),
    ],
}


async def build(directory: Path) -> None:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    rows = []
    for split, utterances in UTTERANCES.items():
        for index, (emotion, text) in enumerate(utterances, 1):
            name = f"{split}-{index:02}"
            seed = 7100 + len(rows)
            path = directory / f"{name}.wav"
            source = directory / f"{name}.qwen.wav"
            record = directory / f"{name}.json"
            spec = dict(split=split, text=text, audio=path.name, source=source.name, seed=seed,
                        emotion=emotion, intensity=0.35, language="ja")
            if record.exists():
                row = json.loads(record.read_text(encoding="utf-8"))
                if (any(row.get(k) != v for k, v in spec.items())
                        or row["sha256"] != hashlib.sha256(path.read_bytes()).hexdigest()
                        or row["source_sha256"] != hashlib.sha256(source.read_bytes()).hexdigest()):
                    raise ValueError(f"Existing sample does not match this corpus: {name}")
            else:
                # Keep incomplete attempts private. Publish metadata only with both files in place.
                original = await qwen.synthesize(text, language="ja", emotion=emotion, intensity=spec["intensity"], seed=seed)
                converted = await rvc.convert(original)
                row = dict(spec, sha256=hashlib.sha256(converted).hexdigest(),
                           source_sha256=hashlib.sha256(original).hexdigest())
                with tempfile.TemporaryDirectory(dir=directory) as staging:
                    tmp = Path(staging)
                    for dest, data in ((source, original), (path, converted),
                                       (record, json.dumps(row, ensure_ascii=False).encode())):
                        part = tmp / dest.name
                        part.write_bytes(data)
                        part.replace(dest)
            rows.append(row)
            print(f"{name}: {text}", flush=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=directory, delete=False) as manifest:
        for row in rows:
            print(json.dumps(row, ensure_ascii=False), file=manifest)
    Path(manifest.name).replace(directory / "manifest.jsonl")


if __name__ == "__main__":
    asyncio.run(build(application_home() / "local_assets/voice/luna-ja-training"))
