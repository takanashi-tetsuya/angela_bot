"""Exercise the native TTS CLI boundary with an isolated executable and model layout."""

import asyncio
from io import BytesIO
import json
import os
from pathlib import Path
import wave

import pytest

from services.voice import qwen


@pytest.fixture
def installation(tmp_path, monkeypatch):
    directory = tmp_path / "qwen checkout"
    model = tmp_path / "weights"
    directory.mkdir()
    for name in qwen.MODEL_FILES:
        target = model / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"fixture")
    presets = directory / "presets/emovoice"
    presets.mkdir(parents=True)
    for token in qwen.EMOTION_FILES:
        (presets / f"ono_anna_{token}.bin").write_bytes(bytes(4096))
    exe = directory / "qwen_tts"
    exe.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys, wave\nfrom pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "assert Path('presets/emovoice/ono_anna_joy.bin').is_file()\n"
        "Path('argv.json').write_text(json.dumps(args))\n"
        "assert not any(k.startswith('QWEN_CUDA_') for k in os.environ)\n"
        "with wave.open(args[args.index('-o')+1], 'wb') as w:\n"
        "    w.setparams((1, 2, 24000, 0, 'NONE', ''))\n"
        "    w.writeframes(bytes(2400))\n"
    )
    exe.chmod(0o755)
    monkeypatch.setenv("ANGELA_QWEN_BIN", str(exe))
    monkeypatch.setenv("ANGELA_HOME", str(tmp_path))
    monkeypatch.setenv("ANGELA_QWEN_MODEL", str(model))
    monkeypatch.setenv("ANGELA_QWEN_ASSETS_DIR", str(directory))
    monkeypatch.delenv("ANGELA_QWEN_DEVICE", raising=False)
    return directory


@pytest.mark.parametrize(("language", "expected_language", "feeling", "intensity", "expected_style", "rate"), [
    ("ja", "Japanese", "happy", 0.5, "joy", "1.040"),
    ("zh", "Chinese", "sad", 1.0, "sad", "0.900"),
    ("en", "English", "angry", 0.0, None, None),
    ("ja", "Japanese", "relaxed", 0.5, None, "0.960"),
])
def test_qwen_speaks_literal_text_with_female_voice(installation, language, expected_language, feeling, intensity,
                                                   expected_style, rate):
    assert qwen.assets_ready()
    sample = '-テスト、[sad] --speaker "ryan"。'
    wav = asyncio.run(qwen.synthesize(sample, language=language, emotion=feeling, intensity=intensity, seed=42))
    args = json.loads((installation / "argv.json").read_text())
    assert [args[args.index(key) + 1] for key in ["-s", "-l", "--text", "--seed"]] == [
        "ono_anna", expected_language, sample, "42"]
    assert "--no-compose" in args
    assert args[args.index("--backend") + 1] == "cpu"
    assert "--int8" in args
    assert (args[args.index("--emotion") + 1] if "--emotion" in args else None) == expected_style
    assert (args[args.index("--rate") + 1] if "--rate" in args else None) == rate
    assert not Path(args[args.index("-o") + 1]).exists()
    with wave.open(BytesIO(wav)) as audio:
        assert (audio.getframerate(), audio.getnchannels(), audio.getsampwidth(), audio.getnframes()) == (24000, 1, 2, 1200)


def test_missing_emotion_vector_is_reported(installation):
    (installation / "presets/emovoice/ono_anna_sad.bin").unlink()
    assert not qwen.assets_ready()
    with pytest.raises(FileNotFoundError, match="ono_anna_sad"):
        asyncio.run(qwen.synthesize("こんにちは", language="ja", emotion="sad"))
    assert asyncio.run(qwen.synthesize("こんにちは", language="ja", emotion="neutral"))


def test_preallocated_download_is_not_used(installation, tmp_path):
    (tmp_path / "weights/model.safetensors.aria2").touch()
    assert not qwen.assets_ready()
    with pytest.raises(OSError, match="incomplete"):
        asyncio.run(qwen.synthesize("こんにちは", language="ja"))
    assert not (installation / "argv.json").exists()


def test_cuda_device_and_segment_bound(installation, tmp_path, monkeypatch):
    profile = tmp_path / "local_assets/voice/profile.toml"
    profile.parent.mkdir(parents=True)
    profile.write_text('qwen_device = "cuda"\n')
    monkeypatch.setenv("QWEN_CUDA_FUSED_TALKER", "1")
    monkeypatch.setenv("QWEN_CUDA_CONVDEC", "1")
    text = "ね" * 1200
    asyncio.run(qwen.synthesize(text, language="ja", emotion="angry"))
    args = json.loads((installation / "argv.json").read_text())
    assert args[args.index("--backend") + 1] == "cuda"
    assert "--int8" not in args
    assert args[args.index("--text") + 1] == text
    monkeypatch.setenv("ANGELA_QWEN_DEVICE", "cpu")
    asyncio.run(qwen.synthesize("你好。", language="zh"))
    args = json.loads((installation / "argv.json").read_text())
    assert args[args.index("--backend") + 1] == "cpu"
    with pytest.raises(ValueError, match="speech segment"):
        asyncio.run(qwen.synthesize(text + "。", language="ja"))
    monkeypatch.setenv("ANGELA_QWEN_DEVICE", "unknown")
    with pytest.raises(ValueError, match="DEVICE"):
        asyncio.run(qwen.synthesize("你好", language="zh"))


@pytest.mark.parametrize("settings", [{"language": "xx"}, {"language": "ja", "emotion": "unknown"},
                                     {"language": "ja", "intensity": float("nan")}, {"language": "zh", "seed": -1}])
def test_rejects_invalid_speech_settings(settings):
    with pytest.raises(ValueError):
        asyncio.run(qwen.synthesize("こんにちは", **settings))


def test_invalid_wav_rejected(installation, monkeypatch):
    async def generate_invalid(command, **kwargs):
        Path(command[command.index("-o") + 1]).write_bytes(b"not a RIFF file")

    monkeypatch.setattr(qwen, "run_local", generate_invalid)
    with pytest.raises(ValueError, match="WAV"):
        asyncio.run(qwen.synthesize("你好", language="zh"))


def test_interrupt_reaps_native_synthesis(installation):
    executable = installation / "qwen_tts"
    executable.write_text("#!/usr/bin/env python3\nimport os, time\nfrom pathlib import Path\n"
                          "Path('running.pid').write_text(str(os.getpid()))\ntime.sleep(60)\n")

    async def interrupt():
        task = asyncio.create_task(qwen.synthesize("你好", language="zh"))
        async with asyncio.timeout(5):
            while not (installation / "running.pid").is_file():
                await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(ProcessLookupError):
            os.kill(int((installation / "running.pid").read_text()), 0)

    asyncio.run(interrupt())
