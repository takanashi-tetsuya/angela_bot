import io
import sys
import wave
from unittest.mock import AsyncMock

import pytest

from services.voice import preview, rvc


def _wav(rate):
    data = io.BytesIO()
    with wave.open(data, "wb") as stream:
        stream.setparams((1, 2, rate, 0, "NONE", ""))
        stream.writeframes(b"\x01\x00" * 32)
    return data.getvalue()


def test_paired_audition_and_reuse_of_exact_source(tmp_path, monkeypatch):
    source, final = tmp_path / "source.wav", tmp_path / "luna.wav"
    source_audio, converted = _wav(24000), _wav(40000)
    synth = AsyncMock(return_value=source_audio)
    convert = AsyncMock(return_value=converted)
    monkeypatch.setattr(preview.qwen, "synthesize", synth)
    monkeypatch.setattr(rvc, "convert", convert)
    monkeypatch.setattr(sys, "argv", ["preview", "準備はできたよ。", "--output", str(final),
                                     "--source-output", str(source), "--emotion", "happy"])
    assert preview.main() == 0
    assert source.read_bytes() == source_audio and final.read_bytes() == converted
    convert.assert_awaited_once_with(source_audio, index_rate=rvc.INDEX_RATE)

    alternative = tmp_path / "luna-035.wav"
    monkeypatch.setattr(sys, "argv", ["preview", "--from-wav", str(source), "--index-rate", "0.35",
                                     "--output", str(alternative)])
    assert preview.main() == 0 and alternative.read_bytes() == converted
    assert synth.await_count == 1
    assert synth.await_args.kwargs["seed"] == 42
    assert convert.await_args.args == (source_audio,) and convert.await_args.kwargs == {"index_rate": 0.35}
    assert preview.main() != 0 and convert.await_count == 2


@pytest.mark.parametrize("emotion, extra, seed", [
    ("happy", [], None), ("soft", [], None), ("excited", ["--seed", "73"], 73),
])
def test_stellar_audition_uses_native_emotion_and_renderer_seed(tmp_path, monkeypatch, emotion, extra, seed):
    path = tmp_path / "preview.wav"
    synth = AsyncMock(return_value=_wav(24000))
    monkeypatch.setattr(preview.stellar, "synthesize", synth)
    monkeypatch.setenv("ANGELA_TTS_BACKEND", "stellar")
    voice = [] if emotion == "happy" else ["--voice", "stellar"]
    monkeypatch.setattr(sys, "argv", ["preview", "ここにいるわ。", *voice, "--emotion", emotion,
                                      "--intensity", "0.8", "--output", str(path), *extra])
    assert preview.main() == 0
    synth.assert_awaited_once_with("ここにいるわ。", language="ja", emotion=emotion, intensity=.8, seed=seed)
    assert path.read_bytes() == synth.return_value
