import hashlib
import json

import pytest


@pytest.fixture
def stellar_pack(tmp_path, monkeypatch):
    """Small private-pack stand-in with the same paths and integrity fields as deployment."""
    from packages.plugins.voice import EMOTIONS

    root = tmp_path / "local_assets/voice/stellar"
    monkeypatch.setenv("ANGELA_HOME", str(tmp_path))
    monkeypatch.delenv("ANGELA_STELLAR_MODEL_DIR", raising=False)
    styles = {s: {"reference": f"references/{s}.wav", "transcript": "ここにいるわ。",
                  "seed": 42 if s == "happy" else 135} for s in EMOTIONS}
    files = {}
    paths = ["base/config.json", "base/model.safetensors", "base/speech_tokenizer/model.safetensors"]
    for name, style in styles.items():
        paths.append(style["reference"])
        if name not in ("neutral", "angry"):
            style.update(adapter=f"adapters/{name}.safetensors", strength=0.5 if name == "sad" else 1.0)
            paths.append(style["adapter"])
    for name in paths:
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(name.encode())
        files[name] = hashlib.sha256(p.read_bytes()).hexdigest()
    python = root / "runtime/bin/python"
    python.parent.mkdir(parents=True)
    python.touch(mode=0o700)
    (root / "runtime/stellar-runtime.lock").touch()
    (root / "manifest.json").write_text(json.dumps(dict(format=1, version="emotions_v1", styles=styles, files=files)))
    return root
