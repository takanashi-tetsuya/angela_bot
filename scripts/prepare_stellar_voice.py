"""Export the inference assets from an emotions_v1 training checkout into a private voice pack."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from packages.protocol.contracts.paths import application_home


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def export(source: Path, target: Path):
    if target.exists():
        raise FileExistsError(f"Use a new destination for the voice pack: {target}")
    corpus = source.parent
    base = corpus.parents[1] / ".runtime/qwen3-tts/training-models/0.6B-Base"
    styles = json.loads((source / "styles.json").read_text())
    strengths = json.loads((source / "inference.json").read_text())
    mapping = json.loads((source / "synthesis_profiles.json").read_text())["source_style"]
    rows = {r["id"]: r for r in map(json.loads, (corpus / "train.jsonl").read_text().splitlines())}
    expected = json.loads((corpus / "reviewed_neutral_v1/profiles.json").read_text())["weights_sha256"]
    if set(mapping) != {"happy", "sad", "neutral", "angry", "soft", "surprised", "excited"}:
        raise ValueError("Expected all seven reviewed emotions")
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent) as scratch:
        pack = Path(scratch, "pack")
        shutil.copytree(base, pack / "base")
        files = {str(p.relative_to(pack)): digest(p) for p in sorted((pack / "base").rglob("*")) if p.is_file()}
        if files["base/model.safetensors"] != expected:
            raise ValueError("Base weights differ from the reviewed model")
        entries = {}
        for emotion, name in mapping.items():
            style = styles[name]
            row = rows[style["ref"]]
            ref = f"references/{row['id']}.wav"
            entry = dict(reference=ref, transcript=row["text"], seed=42 if emotion == "happy" else 135)
            assets = [(corpus / row["audio"], ref, row["audio_sha256"])]
            if "train" in style:
                record = json.loads((source / name / "training.json").read_text())
                if record["base_sha256"] != expected or record["revision"] != "5d83992436eae1d760afd27aff78a71d676296fc":
                    raise ValueError(f"Incompatible {name} adapter")
                adapter = f"adapters/{name}.safetensors"
                entry.update(adapter=adapter, strength=strengths[name])
                assets.append((source / name / "adapter.safetensors", adapter, record["sha256"]))
            for path, rel, sha in assets:
                destination = pack / rel
                destination.parent.mkdir(exist_ok=True)
                shutil.copyfile(path, destination)
                if digest(destination) != sha:
                    raise ValueError(f"Checksum mismatch for {path.name}")
                files[rel] = sha
            entries[emotion] = entry
        manifest = dict(format=1, version="emotions_v1", files=files, styles=entries)
        (pack / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
        python = corpus.parents[1] / ".runtime/qwen3-tts/venv/bin/python"
        subprocess.run([python, "-B", Path(__file__).with_name("export_stellar_runtime.py"), pack / "runtime"],
                       check=True)
        subprocess.run([pack / "runtime/bin/python", "-I", "-B", "-c", "import qwen_tts, torch, soundfile"],
                       cwd=scratch, check=True)
        pack.rename(target)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--output", type=Path, default=application_home() / "local_assets/voice/stellar")
    args = parser.parse_args()
    export(args.source.resolve(), args.output)
