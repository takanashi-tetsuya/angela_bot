"""Offline LunaJP RVC-v2 timbre conversion using the upstream RVC inference CLI."""
import argparse
import asyncio
from contextlib import suppress
from functools import lru_cache
import hashlib
import io
import os
from pathlib import Path
import shutil
import signal
import tempfile
import wave
import zipfile

from packages.protocol.contracts.paths import application_home
from . import run_local


# Fingerprints for the supplied baseline, including its matching retrieval index.
LUNA_FILES = {
    "luna.pth": ("LunaJP_e450_s26550.pth", 55228328,
                 "e8aa4b73f3e62a073d9737918e1edf169b16c4a4241208d50f8460f7fd00e046"),
    "luna.index": ("added_IVF1424_Flat_nprobe_1_LunaJP_v2.index", 175526259,
                   "4ed352bb9900b0e5d2299d0075c8ff1d50a00c7a48723546338a24480eb86684"),
}
INDEX_RATE = 0.65
RMS_MIX = 0.30


@lru_cache(maxsize=8)
def _digest(path: Path, identity: tuple) -> str:
    # identity includes inode and timestamps, so replacing the model invalidates the cache.
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _verify(folder: Path) -> None:
    for name, (_, size, digest) in LUNA_FILES.items():
        path = folder / name
        stat = path.stat()
        if stat.st_size != size or _digest(path, (stat.st_dev, stat.st_ino, stat.st_ctime_ns, stat.st_mtime_ns)) != digest:
            raise ValueError(f"LunaJP asset checksum mismatch: {name}")


def import_luna(archive: Path, folder: Path) -> None:
    """Extract exactly the two known members and publish only a complete verified model."""
    if folder.exists():
        _verify(folder)
        return
    folder.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder.parent, prefix=".luna-") as work:
        staging = Path(work)
        with zipfile.ZipFile(archive) as bundle:
            for target, (member, expected_size, _) in LUNA_FILES.items():
                info = bundle.getinfo(member)
                if info.file_size != expected_size:
                    raise ValueError(f"Unexpected LunaJP member size: {member}")
                path = staging / target
                with bundle.open(info) as source, path.open("xb") as output:
                    shutil.copyfileobj(source, output)
                path.chmod(0o600)
        _verify(staging)
        try:
            staging.rename(folder)
        except OSError:
            # A concurrent import may have published the same pair first.
            if not folder.is_dir():
                raise
            _verify(folder)


def _check_wav(wav: bytes, *, output: bool = False) -> None:
    with wave.open(io.BytesIO(wav)) as stream:
        rate, frames = stream.getframerate(), stream.getnframes()
        if (stream.getnchannels() != 1 or stream.getsampwidth() != 2
                or not 8000 <= rate <= 96000 or not 0 < frames <= 120 * rate
                or (output and rate != 40000)):
            raise ValueError("Expected bounded mono PCM16 WAV audio" + (" at 40 kHz" if output else ""))
        stream.setpos(frames - 1)
        if len(stream.readframes(1)) != 2:
            raise ValueError("Incomplete WAV audio")


async def _runtime(seed):
    home = application_home()
    cache = home / ".cache/rvc"
    root = Path(os.getenv("ANGELA_RVC_ROOT", cache / "upstream")).expanduser().resolve()
    python = Path(os.getenv("ANGELA_RVC_PYTHON", cache / "venv/bin/python")).expanduser().absolute()
    model = home / "local_assets/voice/luna"
    await asyncio.to_thread(_verify, model)
    if not python.is_file() or not (root / "infer/cli.py").is_file():
        raise RuntimeError("Install the local RVC inference runtime")
    env = {key: os.environ[key] for key in ("PATH", "HOME", "LANG", "LC_ALL", "LD_LIBRARY_PATH",
           "CUDA_VISIBLE_DEVICES", "XDG_CACHE_HOME", "TMPDIR") if key in os.environ}
    env.update(TORCH_FORCE_WEIGHTS_ONLY_LOAD="1", HF_HUB_OFFLINE="1", RVC_CUDA_GRAPH="0",
               OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="4", ANGELA_RVC_SEED=str(seed),
               rmvpe_root=str(root / "assets/rmvpe"))
    return python, root, model, env


async def convert(wav: bytes, *, index_rate: float = INDEX_RATE, seed: int = 42) -> bytes:
    """Convert a Qwen speech segment with the private Luna model, preserving its prosody."""
    if not 0 <= index_rate <= 1:
        raise ValueError("RVC index_rate must be between 0 and 1")
    if type(seed) is not int or not 0 <= seed < 2**32:
        raise ValueError("RVC seed must be an unsigned 32-bit integer")
    _check_wav(wav)
    python, root, model, env = await _runtime(seed)
    with tempfile.TemporaryDirectory(prefix="angela-luna-") as name:
        source, target = Path(name) / "qwen.wav", Path(name) / "luna.wav"
        source.write_bytes(wav)
        command = [
            python, Path(__file__).with_name("rvc_worker.py").resolve(),
            "--model", model / "luna.pth", "--index", model / "luna.index",
            "--input", source, "--output", target, "--format", "wav", "--speaker-id", "0",
            "--f0-method", "rmvpe", "--pitch", "0", "--index-rate", str(index_rate),
            "--rms-mix-rate", str(RMS_MIX), "--protect", "0.33",
        ]
        await run_local(command, cwd=root, env=env, timeout=180)
        if target.stat().st_size > 120 * 40000 * 2 + 4096:
            raise ValueError("Luna output exceeds segment limit")
        result = target.read_bytes()
    _check_wav(result, output=True)
    return result


class LunaSession:
    """A single authenticated voice session's offline converter, reachable only over its pipes."""

    def __init__(self):
        self._process = self._startup = self._spawn = self._folder = None
        self._lock = asyncio.Lock()
        self._closed = False

    def warm(self):
        if self._closed:
            return
        if self._startup and not self._startup.done():
            return
        if self._process and self._process.returncode is None:
            return
        self._startup = asyncio.create_task(self._start())
        # Preloading can fail before a spoken response is requested. convert()
        # observes the actual failure; don't log an unhandled background exception.
        self._startup.add_done_callback(lambda job: None if job.cancelled() else job.exception())

    async def _start(self):
        await self._release()
        python, root, model, env = await _runtime(42)
        self._folder = tempfile.TemporaryDirectory(prefix="angela-luna-live-")
        command = [python, Path(__file__).with_name("rvc_worker.py").resolve(), "--conversation",
                   model, self._folder.name, str(INDEX_RATE), str(RMS_MIX)]
        try:
            self._spawn = asyncio.create_task(asyncio.create_subprocess_exec(
                *command, cwd=root, env=env, start_new_session=True,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL))
            self._process = await asyncio.shield(self._spawn)
            self._spawn = None
            async with asyncio.timeout(90):
                if await self._process.stdout.readline() != b"ready\n":
                    raise OSError("Could not prepare the local Luna conversation voice")
        except BaseException:
            await self._release()
            raise

    async def _release(self):
        if self._spawn:
            with suppress(OSError):
                self._process = await self._spawn
            self._spawn = None
        child, self._process = self._process, None
        if child is not None and child.returncode is None:
            with suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
            await child.wait()
        if self._folder:
            self._folder.cleanup()
            self._folder = None

    async def convert(self, wav):
        _check_wav(wav)
        async with self._lock:
            if self._closed:
                raise RuntimeError("Luna conversation has ended")
            self.warm()
            await asyncio.shield(self._startup)
            if self._closed:
                raise RuntimeError("Luna conversation has ended")
            child = self._process
            folder = Path(self._folder.name)
            source, target = folder / "qwen.wav", folder / "luna.wav"
            try:
                source.write_bytes(wav)
                async with asyncio.timeout(120):
                    child.stdin.write(b"C\n")
                    await child.stdin.drain()
                    if await child.stdout.readline() != b"done\n":
                        raise OSError("Luna conversation conversion failed")
                if target.stat().st_size > 120 * 40000 * 2 + 4096:
                    raise ValueError("Luna output exceeds segment limit")
                result = target.read_bytes()
                _check_wav(result, output=True)
                return result
            except BaseException:
                # An interrupted conversion must not emit a stale completion for
                # the next turn. Reap upstream ffmpeg subprocesses along with RVC.
                await self._release()
                raise
            finally:
                source.unlink(missing_ok=True)
                target.unlink(missing_ok=True)

    async def close(self):
        self._closed = True
        job, self._startup = self._startup, None
        if job and not job.done():
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)
        await self._release()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Import the LunaJP baseline for offline RVC inference")
    parser.add_argument("archive", type=Path, help="LunaJP_e450_s26550_RVCv2_RMVPE.zip")
    args = parser.parse_args()
    destination = application_home() / "local_assets/voice/luna"
    import_luna(args.archive, destination)
    print(f"Verified LunaJP v2 model and retrieval index in {destination}")
