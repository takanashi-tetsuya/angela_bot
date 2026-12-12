"""Install the pinned public inference runtimes and models for a source checkout."""
from __future__ import annotations

import fcntl
import hashlib
import logging
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from urllib.request import Request, urlopen

from angela.config import Config

from .assets import (
    EMBED_FILES,
    EMBED_REVISION,
    LLAMA_RELEASES,
    LLAMA_VERSION,
    QWEN_FILES,
    QWEN_PRESET_HASHES,
    QWEN_PRESETS,
    QWEN_RELEASES,
    QWEN_REVISION,
    QWEN_SOURCE_HASH,
    QWEN_TTS_VERSION,
    VISION_FILES,
    VISION_REVISION,
    WHISPER_FILES,
    WHISPER_REVISION,
    WHISPER_SOURCE_HASH,
    WHISPER_VERSION,
)

log = logging.getLogger(__name__)


def file_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify(path: Path, expected: str, size: int | None) -> bool:
    if not path.is_file():
        return False
    info = path.stat()
    if size is not None and info.st_size != size:
        return False
    stamp = path.with_name(path.name + ".verified")
    identity = verified_identity(info, expected)
    if stamp.is_file() and stamp.read_text(encoding="ascii") == identity:
        return True
    if file_hash(path) != expected:
        return False
    stamp.write_text(identity, encoding="ascii")
    return True


def verified_identity(info: os.stat_result, expected: str) -> str:
    return f"{expected}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}\n"


def download(url: str, path: Path, checksum: str, size: int | None = None) -> Path:
    if verify(path, checksum, size):
        return path
    if path.exists():
        raise ValueError(f"Existing file has an unexpected checksum: {path}. Move it aside and retry.")
    if os.getenv("ANGELA_SETUP_OFFLINE") == "1":
        raise OSError(f"Offline setup is missing {path}")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".download")
    print(f"Downloading {path.name} …", file=sys.stderr, flush=True)
    for attempt in range(3):
        offset = partial.stat().st_size if size and partial.is_file() else 0
        if size is not None and offset == size:
            break
        if size is not None and offset > size:
            offset = 0
        try:
            request = Request(url, headers={"Range": f"bytes={offset}-"} if offset else {})
            with urlopen(request, timeout=60) as response:
                if response.status == 206:
                    if size is None or response.headers.get("Content-Range") != f"bytes {offset}-{size - 1}/{size}":
                        raise OSError("Unexpected download range")
                elif response.status == 200:
                    offset = 0
                else:
                    raise OSError(f"Unexpected download status {response.status}")
                with partial.open("ab" if offset else "wb") as stream:
                    shutil.copyfileobj(response, stream, 1024 * 1024)
            if size is not None and partial.stat().st_size != size:
                raise OSError("Download is incomplete")
            break
        except OSError:
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)
    if file_hash(partial) != checksum:
        partial.unlink()
        raise ValueError(f"Checksum mismatch: {path.name}")
    partial.replace(path)
    path.with_name(path.name + ".verified").write_text(verified_identity(path.stat(), checksum), encoding="ascii")
    return path


def model_source(directory: Path) -> Path:
    """Reuse either layout from an existing installation, including pre-v2 downloads."""
    assets = next(parent for parent in directory.parents if parent.name == "assets")
    home = assets.parent
    source = Path(os.getenv("ANGELA_MODEL_SOURCE") or home).expanduser().resolve()
    relative = directory.relative_to(assets)
    current = source / "assets" / relative
    if current.is_dir() and current != directory:
        return current
    category, *parts = relative.parts
    legacy = ".cache/voice" if category == "voice" else "data/models"
    return (source / legacy).joinpath(*parts)


def reuse(source: Path, path: Path, digest: str, size: int | None = None) -> None:
    if path.exists() or not source.is_file():
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as folder:
        candidate = Path(folder) / "model"
        shutil.copyfile(source, candidate)
        if (size is not None and candidate.stat().st_size != size) or file_hash(candidate) != digest:
            raise ValueError(f"Local model has an unexpected checksum: {source}")
        candidate.replace(path)
        path.with_name(path.name + ".verified").write_text(verified_identity(path.stat(), digest), encoding="ascii")


def weights(repository: str, revision: str, files: dict, directory: Path) -> None:
    source_dir = model_source(directory)
    for name, (size, digest) in files.items():
        path = directory / name
        reuse(source_dir / name, path, digest, size)
        url = f"https://huggingface.co/{repository}/resolve/{revision}/{name}"
        download(url, path, digest, size)


def vision_server(cache: Path, models: Path, arch: str) -> Path | str:
    explicit = os.getenv("ANGELA_VISION_SERVER")
    if explicit and not (Path(explicit).is_file() and os.access(explicit, os.X_OK)):
        raise ValueError("ANGELA_VISION_SERVER must point to an executable llama-server")
    for candidate in (explicit, shutil.which("llama-server"), models / "llama-server"):
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return candidate
    target = cache / f"llama-{LLAMA_VERSION}"
    binary = target / "llama-server"
    if not binary.is_file():
        cpu, digest = LLAMA_RELEASES[arch]
        archive = f"llama-{LLAMA_VERSION}-bin-ubuntu-{cpu}.tar.gz"
        base = f"https://github.com/ggml-org/llama.cpp/releases/download/{LLAMA_VERSION}"
        bundle = download(f"{base}/{archive}", cache / archive, digest)
        with tempfile.TemporaryDirectory(dir=cache) as work, tarfile.open(bundle, "r:gz") as packed:
            packed.extractall(work, filter="data")
            (Path(work) / target.name).replace(target)
    subprocess.run([binary, "--version"], stdout=subprocess.DEVNULL, check=True, timeout=15)
    return binary


def qwen_tts(arch: str, home: Path) -> None:
    assets = home / "assets/voice/qwen3-tts"
    binary = assets / "qwen_tts"
    model = assets / "qwen3-tts-0.6b"
    source = model_source(assets)
    base = f"https://github.com/gabriele-mastrapasqua/qwen3-tts/releases/download/{QWEN_TTS_VERSION}"
    reuse(source / "qwen_tts", binary, QWEN_RELEASES[arch])
    download(f"{base}/qwen_tts-linux-{arch}", binary, QWEN_RELEASES[arch])
    if not os.access(binary, os.X_OK):
        binary.chmod(0o755)
    try:
        subprocess.run([binary, "--help"], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                       check=True, timeout=15)
    except subprocess.CalledProcessError as error:
        detail = error.stderr.decode(errors="replace").strip()
        raise RuntimeError(f"Qwen3-TTS could not start. The bundled binary needs glibc and OpenBLAS "
                           f"(libopenblas0-pthread on Debian or Ubuntu). Set voice.qwen_binary to use "
                           f"another build. {detail}") from error
    base = f"https://raw.githubusercontent.com/gabriele-mastrapasqua/qwen3-tts/{QWEN_PRESETS}/presets/emovoice"
    presets = assets / "presets/emovoice"
    for name, checksum in QWEN_PRESET_HASHES.items():
        path = presets / name
        reuse(source / "presets/emovoice" / name, path, checksum, 4096)
        download(f"{base}/{name}", path, checksum, 4096)
    weights("Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice", QWEN_REVISION, QWEN_FILES, model)


WORKER_SOURCE = Path(__file__).parents[1] / "voice/qwen_worker.c"


def worker_binary(home: Path) -> Path:
    name = f"angela-tts-{QWEN_TTS_VERSION}-{file_hash(WORKER_SOURCE)[:12]}"
    return home / "assets/voice/qwen3-tts" / name


def prepare_worker(home: Path, cache: Path) -> None:
    target = worker_binary(home)
    if os.access(target, os.X_OK):
        return
    url = f"https://codeload.github.com/gabriele-mastrapasqua/qwen3-tts/tar.gz/refs/tags/{QWEN_TTS_VERSION}"
    archive = download(url, cache / f"qwen3-tts-{QWEN_TTS_VERSION}.tar.gz", QWEN_SOURCE_HASH)
    log.info("Building the resident Qwen3-TTS worker")
    with tempfile.TemporaryDirectory(dir=cache) as work, tarfile.open(archive, "r:gz") as packed:
        packed.extractall(work, filter="data")
        source = Path(work) / f"qwen3-tts-{QWEN_TTS_VERSION.lstrip('v')}"
        shutil.copyfile(WORKER_SOURCE, source / "main.c")
        subprocess.run(["make", "-s", "-j4", "blas"], cwd=source, check=True, timeout=1200,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        (source / "qwen_tts").replace(target)


def whisper_cli(cache: Path) -> None:
    if shutil.which("whisper-cli"):
        return
    if not shutil.which("cmake") or not shutil.which("c++"):
        raise FileNotFoundError("Install CMake and a C++ compiler to build whisper-cli.")
    url = f"https://codeload.github.com/ggml-org/whisper.cpp/tar.gz/refs/tags/v{WHISPER_VERSION}"
    archive = download(url, cache / f"whisper-{WHISPER_VERSION}.tar.gz", WHISPER_SOURCE_HASH)
    source = cache / f"whisper.cpp-{WHISPER_VERSION}"
    if not source.is_dir():
        with tempfile.TemporaryDirectory(dir=cache) as work, tarfile.open(archive, "r:gz") as packed:
            packed.extractall(work, filter="data")
            (Path(work) / source.name).replace(source)
    build = source / "build"
    subprocess.run(["cmake", "-S", source, "-B", build, "-DCMAKE_BUILD_TYPE=Release", "-DBUILD_SHARED_LIBS=OFF",
                    "-DWHISPER_BUILD_EXAMPLES=ON", "-DWHISPER_BUILD_TESTS=OFF", "-DWHISPER_BUILD_SERVER=OFF",
                    "-DGGML_NATIVE=OFF", "-DGGML_CCACHE=OFF"], check=True, timeout=120)
    subprocess.run(["cmake", "--build", build, "--target", "whisper-cli", "--parallel", "4"],
                   check=True, timeout=1200)
    target = Path(sys.executable).parent / "whisper-cli"
    partial = target.with_name("whisper-cli.new")
    shutil.copy2(build / "bin/whisper-cli", partial)
    partial.replace(target)


def prepare(config: Config, *, desktop: bool) -> Path | None:
    home = config.home
    cache = home / ".cache/bootstrap/media"
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    arch = platform.machine()
    with (cache / "install.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        chat = any(route.base_url == "managed" for route in config.models.routes.values())
        embedding = config.memory.embedder.base_url == "managed"
        vision = home / "assets/models/qwen3-vl"
        binary = Path(vision_server(cache, vision, arch)) if chat or embedding else None
        if embedding:
            weights("Qwen/Qwen3-Embedding-0.6B-GGUF", EMBED_REVISION, EMBED_FILES, home / "assets/models/embedding")
        if chat:
            weights("Qwen/Qwen3-VL-4B-Instruct-GGUF", VISION_REVISION, VISION_FILES, vision)
        if desktop and config.voice.engine == "qwen" and config.voice.qwen_binary == "assets/voice/qwen3-tts/qwen_tts":
            qwen_tts(arch, home)
            if config.voice.resident_qwen:
                try:
                    prepare_worker(home, cache)
                except (OSError, subprocess.SubprocessError) as exc:
                    log.warning("Resident voice unavailable (%s). Install make, GCC and OpenBLAS headers. "
                                "Using per-clause synthesis.", exc)
        if desktop and config.voice.microphone and config.voice.whisper_binary == "whisper-cli":
            whisper_cli(cache)
            weights("ggerganov/whisper.cpp", WHISPER_REVISION, WHISPER_FILES, home / "assets/models/whisper")
        return binary
