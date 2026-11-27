"""Validate metered-network installs with a local model cache and shipped voices."""
import hashlib

import pytest

from scripts import bootstrap_media
from services.voice import luna_emotion, qwen


@pytest.mark.parametrize("intact", [True, False])
def test_existing_model_is_copied_and_verified_without_network(tmp_path, monkeypatch, intact):
    home = tmp_path / "target"
    source_root = tmp_path / "previous"
    relative = "data/models/test"
    source = source_root / relative / "weights.gguf"
    source.parent.mkdir(parents=True)
    payload = b"valid weight fixture"
    source.write_bytes(payload if intact else b"invalid asset data")
    monkeypatch.setenv("ANGELA_HOME", str(home))
    monkeypatch.setenv("ANGELA_MODEL_SOURCE", str(source_root))
    monkeypatch.setattr(bootstrap_media, "urlopen", lambda *a, **kw: pytest.fail("Unexpected network access"))
    files = {source.name: (len(payload), hashlib.sha256(payload).hexdigest())}
    target = home / relative / source.name
    if intact:
        bootstrap_media.weights("repository", "revision", files, target.parent)
        bootstrap_media.weights("repository", "revision", files, target.parent)
        assert target.read_bytes() == source.read_bytes() == payload
    else:
        with pytest.raises(ValueError, match="unexpected checksum"):
            bootstrap_media.weights("repository", "revision", files, target.parent)
        assert not target.exists()


def test_packaged_voice_works_without_private_assets(tmp_path, monkeypatch):
    monkeypatch.setenv("ANGELA_HOME", str(tmp_path))
    neutral, applied = luna_emotion.condition("neutral", 0, tmp_path)
    happy, mixed = luna_emotion.condition("happy", 0.5, tmp_path)
    assert not applied and mixed
    assert luna_emotion.read_vector(neutral) == luna_emotion.read_vector(qwen.trained_luna_speaker())
    assert luna_emotion.read_vector(happy) != luna_emotion.read_vector(neutral)
