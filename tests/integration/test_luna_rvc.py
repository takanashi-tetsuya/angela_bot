import asyncio
import hashlib
import io
import os
import struct
import sys
from pathlib import Path
import wave
import zipfile

import pytest

from services.voice import rvc


def pcm(rate):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setparams((1, 2, rate, 0, "NONE", ""))
        wav.writeframes(struct.pack("<200h", *range(200)))
    return buf.getvalue()


def test_import_checks_pair_before_publishing_and_preserves_source(tmp_path, monkeypatch):
    files = {f"luna.{ext}": (f"src.{ext}", len(data), hashlib.sha256(data).hexdigest())
             for ext, data in [("index", b"abc"), ("pth", b"1234")]}
    monkeypatch.setattr(rvc, "LUNA_FILES", files)
    archive, folder = tmp_path / "sample.zip", tmp_path / "private/luna"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("src.index", b"abc")
        z.writestr("src.pth", b"1234")
        z.writestr("../unused", b"never imported")
    original = archive.read_bytes()
    rvc.import_luna(archive, folder)
    rvc.import_luna(archive, folder)
    assert archive.read_bytes() == original
    assert sorted(p.name for p in folder.iterdir()) == ["luna.index", "luna.pth"]
    assert not (folder.parent / "unused").exists()
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("src.index", b"xyz")
        z.writestr("src.pth", b"1234")
    with pytest.raises(ValueError, match="checksum"):
        rvc.import_luna(archive, folder.parent / "second")
    assert not (folder.parent / "second").exists()


def test_conversion_passes_source_index_and_pitch_to_local_cli(tmp_path, monkeypatch):
    source = pcm(24000)
    target = pcm(40000)
    cache = tmp_path / ".cache/rvc"
    (cache / "upstream/infer").mkdir(parents=True)
    (cache / "venv/bin").mkdir(parents=True)
    (cache / "upstream/infer/cli.py").touch()
    (cache / "venv/bin/python").touch()
    monkeypatch.setenv("ANGELA_HOME", str(tmp_path))
    monkeypatch.delenv("ANGELA_RVC_ROOT", raising=False)
    monkeypatch.delenv("ANGELA_RVC_PYTHON", raising=False)
    monkeypatch.setattr(rvc, "_verify", lambda folder: None)

    async def engine(command, *, cwd, env, timeout):
        options = dict(zip(command[2::2], command[3::2]))
        assert command[1].name == "rvc_worker.py" and env["ANGELA_RVC_SEED"] == "42"
        assert cwd == cache / "upstream"
        assert env["TORCH_FORCE_WEIGHTS_ONLY_LOAD"] == "1" and env["HF_HUB_OFFLINE"] == "1"
        assert options["--model"] == tmp_path / "local_assets/voice/luna/luna.pth"
        assert options["--index"].name == "luna.index" and float(options["--index-rate"]) == 0.35
        assert options["--f0-method"] == "rmvpe" and options["--pitch"] == "0"
        assert options["--input"].read_bytes() == source
        options["--output"].write_bytes(target)
    monkeypatch.setattr(rvc, "run_local", engine)
    assert asyncio.run(rvc.convert(source, index_rate=0.35)) == target


def test_reject_incomplete_audio():
    with pytest.raises(ValueError, match="Incomplete"):
        asyncio.run(rvc.convert(pcm(24000)[:-2]))


def test_conversation_reuses_one_worker_and_reaps_interrupted_audio(tmp_path, monkeypatch):
    # Exercise the real subprocess transport without requiring CUDA or private weights.
    executable = tmp_path / "worker"
    executable.write_text(f"#!{sys.executable}\n" + """
import sys, time, wave
from pathlib import Path
folder = Path(sys.argv[4])
print('ready', flush=True)
for i, command in enumerate(sys.stdin):
    assert command == 'C\\n'
    if i == 2:
        (folder / 'converting').touch()
        time.sleep(30)
    with wave.open(str(folder/'qwen.wav')) as source:
        samples = source.readframes(source.getnframes())
    with wave.open(str(folder / 'luna.wav'),'wb') as out:
        out.setparams((1,2,40000,0,'NONE',''))
        out.writeframes(samples)
    print('done', flush=True)
""")
    executable.chmod(0o700)

    async def runtime(_seed):
        return executable, tmp_path, tmp_path, os.environ.copy()
    monkeypatch.setattr(rvc, "_runtime", runtime)

    async def exercise():
        session = rvc.LunaSession()
        try:
            session.warm()
            job = session._startup
            session.warm()
            assert job is session._startup
            assert await session.convert(pcm(24000)) == pcm(40000)
            child = session._process
            workspace = Path(session._folder.name)
            assert await session.convert(pcm(24000)) == pcm(40000)
            assert child is session._process and not list(workspace.iterdir())
            pending = asyncio.create_task(session.convert(pcm(24000)))
            async with asyncio.timeout(3):
                while not (workspace / "converting").is_file():
                    await asyncio.sleep(.01)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert child.returncode is not None and not workspace.exists()
            assert await session.convert(pcm(24000)) == pcm(40000)
            second = session._process
        finally:
            await session.close()
        assert second.returncode is not None and session._process is None
        session.warm()
        with pytest.raises(RuntimeError, match="ended"):
            await session.convert(pcm(24000))
        assert session._startup is None

    asyncio.run(exercise())


@pytest.mark.parametrize("value", [-0.01, 1.01, float("nan")])
def test_reject_invalid_index_rate(value):
    with pytest.raises(ValueError, match="index_rate"):
        asyncio.run(rvc.convert(pcm(24000), index_rate=value))


@pytest.mark.skipif(os.getenv("ANGELA_TEST_LUNA") != "1", reason="requires private RVC assets")
def test_real_luna_model_and_retrieval_mix():
    from array import array
    from services.voice.tts import synthesize

    source = synthesize("Hello, Angela.", voice="en+f2")

    async def compare():
        single_shots = [await rvc.convert(source, index_rate=ratio, seed=42) for ratio in (0.0, 0.65)]
        conversation = rvc.LunaSession()
        try:
            return *single_shots, await conversation.convert(source)
        finally:
            await conversation.close()

    without_index, with_index, warm = asyncio.run(compare())
    with wave.open(io.BytesIO(without_index)) as first, wave.open(io.BytesIO(with_index)) as second:
        assert first.getparams() == second.getparams() and second.getframerate() == 40000
        a = array("h", first.readframes(first.getnframes()))
        b = array("h", second.readframes(second.getnframes()))
        assert max(b) - min(b) > 1000
        assert sum(abs(left - right) for left, right in zip(a, b)) / len(a) > 10
        with wave.open(io.BytesIO(warm)) as warm_output:
            assert warm_output.getparams() == second.getparams()
            live = array("h", warm_output.readframes(warm_output.getnframes()))
            assert sum(abs(left - right) for left, right in zip(live, b)) / len(b) < 2
