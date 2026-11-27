import io
import struct
import wave

import numpy as np
import pytest

from packages.protocol.events import validate_event
from services.voice.asr import transcribe
from services.voice.desktop_audio import playback_data
from services.voice.lipsync import mouth_frames
from services.voice.tts import synthesize


def test_stereo_lipsync_preserves_partial_frame_and_closes_mouth():
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setparams((2, 2, 1000, 0, "NONE", "not compressed"))
        wav.writeframes(struct.pack("<6h", 0, 0, 0, 0, -16384, 16384))
    frames = list(mouth_frames(buffer.getvalue(), frame_ms=2))
    assert [(f.time_seconds, f.mouth_open) for f in frames] == [(0.0, 0.0), (0.002, 1.0), (0.003, 0.0)]
    for frame in frames:
        validate_event({"type": "avatar.state", "payload": {"mouth_open": frame.mouth_open}})


def test_transcribe_reads_only_the_requested_model_and_audio(tmp_path, monkeypatch):
    audio = tmp_path / "sample file.wav"
    with wave.open(str(audio), "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(bytes(3200))
    model = tmp_path / "model.bin"
    model.touch()
    engine = tmp_path / "whisper-cli"
    engine.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\nfrom pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "assert Path(args[args.index('-f') + 1]).name == 'sample file.wav'\n"
        "assert Path(args[args.index('-m') + 1]).name == 'model.bin'\n"
        "assert args[args.index('-l') + 1] == 'zh'\n"
        "Path(args[args.index('-of') + 1] + '.txt').write_text(' 語音測試。\\n', encoding='utf-8')\n"
    )
    engine.chmod(0o755)
    monkeypatch.setattr("services.voice.asr.find_executable", lambda name: str(engine))
    assert transcribe(audio, model, language="zh") == "語音測試。"


def test_local_synthesis_emits_a_wav_for_lipsync():
    try:
        speech = synthesize("你好。")
    except FileNotFoundError:
        pytest.skip("eSpeak NG is not installed")
    frames = list(mouth_frames(speech))
    assert frames[-1].time_seconds > 0 and frames[-1].mouth_open == 0
    assert any(frame.mouth_open > 0 for frame in frames)


def test_playback_removes_edge_silence_without_moving_lips_or_clipping_speech():
    try:
        speech = synthesize("Angela", voice="en+f2")
    except FileNotFoundError:
        pytest.skip("eSpeak NG is not installed")
    with wave.open(io.BytesIO(speech)) as original:
        rate = original.getframerate()
        spoken = original.readframes(original.getnframes())
    word = np.trim_zeros(np.frombuffer(spoken, "<i2")).tobytes()
    phrase = word + bytes(rate) + word

    def encode(samples):
        out = io.BytesIO()
        with wave.open(out, "wb") as stream:
            stream.setparams((1, 2, rate, 0, "NONE", ""))
            stream.writeframes(samples)
        return out.getvalue()

    _, pcm, envelope = playback_data(encode(bytes(rate * 2) + phrase + bytes(rate * 2)))
    assert phrase in pcm
    assert len(pcm) < len(phrase) + rate
    assert envelope == [round(f.mouth_open, 3) for f in mouth_frames(encode(pcm))]
