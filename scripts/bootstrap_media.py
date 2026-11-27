"""Install the pinned public inference runtimes and models for a source checkout."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from urllib.request import Request, urlopen

from packages.protocol.contracts.paths import application_home
from scripts.prepare_visual_model import FILES as VISION_FILES, REVISION as VISION_REVISION
from services.voice import find_executable, qwen
from services.voice.settings import option


LLAMA_VERSION = "b11387"
LLAMA_RELEASES = {
    "x86_64": ("x64", "1bd4c897884fa67a3b729653801872b15a1b48e6dff90ab194399c9d4a013dee"),
    "aarch64": ("arm64", "07982c591a440430076bbffb6cffb58f5241e239d4d1d57561128f86bf910025"),
}
QWEN_TTS_VERSION = "v0.23.0"
QWEN_RELEASES = {
    "x86_64": "2bc83de6f424752de50d359306be0649eedf1ce392256552fa63bcef8c6b2775",
    "aarch64": "7c3a6a6844f4a3a5896d3ef3a486a960f3da16596d6c9aff13e53f3b11dab8bb",
}
QWEN_PRESETS = "ef339be58a778b062e1c14382347964552eae007"
QWEN_PRESET_HASHES = {
    "dir_ang.bin": "014b9298fb7638339da07db47dd4c700d25a8d81b42f31ce608418ea2eba1b68",
    "dir_disgust.bin": "3fe47d27e9d0d23c4d87af46d6519e747dd8fe01b8d919299d9e820ca2ebedb5",
    "dir_fear.bin": "0f730b18cf3e27d5c16aaf822364232626de696ca96bb653ff3da6e5ac8a2c90",
    "dir_joy.bin": "7923f56f61b367c22883791d34900c6e9e984da6a890a9772c757d09b42851a0",
    "dir_sad.bin": "f3c87d8fd9ac6b54b1682c6df8e28ba4d0d8a0fcb744257ed337483ee3da36a3",
    "dir_surprise.bin": "7228cd9d2e11e2b54ed41a7b648a7a61f7cd4aafd381de9b030474c522299e05",
    "ono_anna_ang.bin": "3b42ae61ea03a125a3b0c26c84e38d23771cf26f67a811e397b3b56a0ba2855d",
    "ono_anna_disgust.bin": "6479287e354c01c1e3a0e20850e1c01d71b5d7beebb4bbf3f47b809a31b99ef7",
    "ono_anna_fear.bin": "e8cf233298ccf147cdd5c7e8c60a3a3b8993a2dabf4acf8fdea85106b22911c6",
    "ono_anna_joy.bin": "891e30766cd17bbe6c450c95bdcf732c753cc4c37be9cc2a929dc2c3e698b286",
    "ono_anna_sad.bin": "b74a317111b5080e3094de560ba9d7b22ec7abfcef3769901b51a1b78ad2ff7d",
    "ono_anna_surprise.bin": "dd8a53e267517acd2ff64d2a8360a601ed9a8fc5b609ab3139e2478501c0f1bb",
}
QWEN_REVISION = "85e237c12c027371202489a0ec509ded67b5e4b5"
QWEN_FILES = {
    "config.json": (4908, "81aca2b6fac304944d8acf345272d8a9a727d5fc2e2e66b222ab4729340c7455"),
    "merges.txt": (1671839, "599bab54075088774b1733fde865d5bd747cbcc7a547c5bc12610e874e26f5e3"),
    "vocab.json": (2776833, "ca10d7e9fb3ed18575dd1e277a2579c16d108e32f27439684afa0e10b1440910"),
    "model.safetensors": (1811626576, "bc3c7e785eb961179c25450d1acff03f839e0002f2f3a5aeb67b5735c0fa2adb"),
    "speech_tokenizer/config.json": (2336, "ee65bb901c876664ab8707c487157aa1a6ee57c65969b28fb5ec9dc211e68167"),
    "speech_tokenizer/model.safetensors": (682293092, "836b7b357f5ea43e889936a3709af68dfe3751881acefe4ecf0dbd30ba571258"),
}
WHISPER_VERSION = "1.9.6"
WHISPER_SOURCE_HASH = "7ab15dc88022d2425ad94dcffd8abbf1b6d7018089b4e48d6b40780738e0b445"
WHISPER_REVISION = "f281eb45af861ab5e5297d23694b7d46e090c02c"
WHISPER_FILES = {
    "ggml-small-q5_1.bin": (190085487, "ae85e4a935d7a567bd102fe55afc16bb595bdb618e11b2fc7591bc08120411bb"),
    "ggml-tiny-q5_1.bin": (32152673, "818710568da3ca15689e31a743197b520007872ff9576237bda97bd1b469c3d7"),
}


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


def weights(repository: str, revision: str, files: dict, directory: Path) -> None:
    source_home = os.getenv("ANGELA_MODEL_SOURCE")
    source_dir = (Path(source_home).expanduser().resolve() / directory.relative_to(application_home())
                  if source_home else None)
    for name, (size, digest) in files.items():
        path = directory / name
        if source_dir is not None and not path.exists() and (source := source_dir / name).is_file():
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            print(f"Copying local {name} …", file=sys.stderr, flush=True)
            with tempfile.TemporaryDirectory(dir=path.parent) as folder:
                candidate = Path(folder) / "model"
                shutil.copyfile(source, candidate)
                if candidate.stat().st_size != size or file_hash(candidate) != digest:
                    raise ValueError(f"Local model has an unexpected checksum: {source}")
                candidate.replace(path)
                path.with_name(path.name + ".verified").write_text(
                    verified_identity(path.stat(), digest), encoding="ascii",
                )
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


def qwen_tts(arch: str) -> None:
    binary, assets, model = qwen._paths()
    if not binary.is_file():
        if os.getenv("ANGELA_QWEN_BIN"):
            raise ValueError("ANGELA_QWEN_BIN must point to an executable qwen_tts")
        base = f"https://github.com/gabriele-mastrapasqua/qwen3-tts/releases/download/{QWEN_TTS_VERSION}"
        download(f"{base}/qwen_tts-linux-{arch}", binary, QWEN_RELEASES[arch]).chmod(0o755)
    try:
        subprocess.run([binary, "--help"], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                       check=True, timeout=15)
    except subprocess.CalledProcessError as error:
        detail = error.stderr.decode(errors="replace").strip()
        raise RuntimeError(f"Qwen3-TTS could not start. The bundled binary needs glibc and OpenBLAS "
                           f"(libopenblas0-pthread on Debian or Ubuntu). Set ANGELA_QWEN_BIN to use "
                           f"another build. {detail}") from error
    base = f"https://raw.githubusercontent.com/gabriele-mastrapasqua/qwen3-tts/{QWEN_PRESETS}/presets/emovoice"
    presets = assets / "presets/emovoice"
    for name, checksum in QWEN_PRESET_HASHES.items():
        path = presets / name
        if not path.is_file():
            download(f"{base}/{name}", path, checksum, 4096)
    if not os.getenv("ANGELA_QWEN_MODEL"):
        weights("Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice", QWEN_REVISION, QWEN_FILES, model)
    qwen._check_installation(binary, assets, model, qwen.EMOTION_FILES)


def whisper_cli(cache: Path) -> None:
    try:
        find_executable("whisper-cli")
        return
    except FileNotFoundError:
        pass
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


def prepare() -> None:
    from dotenv import dotenv_values
    from services.core.chatbot.settings import dotenv_paths
    from services.core.plugin_manager import load_voice

    # Use the same precedence as the Core without importing provider secrets into bootstrap.
    for file in dotenv_paths():
        if file.is_file():
            for key, value in dotenv_values(file).items():
                if value is not None and (key.startswith(("ANGELA_QWEN_", "ANGELA_STELLAR_"))
                                          or key in {"ANGELA_TTS_BACKEND", "ANGELA_VISION_SERVER",
                                                     "ANGELA_WHISPER_MODEL"}):
                    os.environ.setdefault(key, value)
    home = application_home()
    cache = home / ".cache/bootstrap/media"
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (cache / "install.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        arch = platform.machine()
        vision = home / "data/models/qwen3-vl"
        os.environ["ANGELA_VISION_SERVER"] = str(vision_server(cache, vision, arch))
        whisper_cli(cache)

        backend = option("backend", "ANGELA_TTS_BACKEND", "")
        if not backend:
            backend = "stellar" if load_voice().status()["available"] else "qwen-luna-direct"
            os.environ["ANGELA_TTS_BACKEND"] = backend
        if backend.startswith("qwen") and backend != "qwen-custom":
            qwen_tts(arch)
        weights("Qwen/Qwen3-VL-4B-Instruct-GGUF", VISION_REVISION, VISION_FILES, vision)
        if not os.getenv("ANGELA_WHISPER_MODEL"):
            weights("ggerganov/whisper.cpp", WHISPER_REVISION, WHISPER_FILES, home / "data/models/whisper")


def main() -> int:
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--setup-only", action="store_true")
    parser.add_argument("--no-models", action="store_true")
    options, args = parser.parse_known_args()
    if not options.no_models:
        prepare()
    if options.setup_only:
        return 0
    from apps.desktop.launcher import main as launch

    return launch(args)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, tarfile.TarError) as error:
        raise SystemExit(f"Angela setup failed: {error}") from None
