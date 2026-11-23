import io
import sys
import wave
from unittest.mock import AsyncMock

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
    assert convert.await_args.args == (source_audio,) and convert.await_args.kwargs == {"index_rate": 0.35}
    assert preview.main() != 0 and convert.await_count == 2
