"""Set up the source checkout and replace this process with the desktop launcher."""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
from urllib.request import urlopen
import zipfile

from apps.desktop.launcher import GODOT_VERSION, find_godot, godot_version


ROOT = Path(__file__).resolve().parents[1]
VENV = ROOT / ".venv"
CACHE = ROOT / ".cache" / "bootstrap"
UV_VERSION = "0.13.9"
# SHA-256 values from the official, versioned release assets.
UV_HASHES = {
    "x86_64": "a7fbaff2b9a271d85c1bdb540941090fd1ce011797b4abeb48e4dcd39c2471d5",
    "aarch64": "0797542018e541a9288855df555c8077eed06f7a47d206362030480e8ecc9f3d",
}
GODOT_HASHES = {
    "x86_64": "cadd3204e728a35d3f13adb7fd0d7902636b79f6b95c40c265eb73b6c35329e4",
    "arm64": "5dd0d86405cf7e8adf79fb6377b38ba682a2846cb378ffe5364f38c01ad29b9d",
}


def install_binary(url: str, sha256: str, member: str, destination: Path) -> Path:
    if os.access(destination, os.X_OK):
        return destination
    destination.parent.mkdir(parents=True, exist_ok=True)
    print(f"Downloading {url.rsplit('/', 1)[-1]} …", file=sys.stderr, flush=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as work:
        archive = Path(work) / "download"
        digest = hashlib.sha256()
        with urlopen(url, timeout=60) as response, archive.open("wb") as output:
            while chunk := response.read(1024 * 1024):
                digest.update(chunk)
                output.write(chunk)
        if digest.hexdigest() != sha256:
            raise RuntimeError(f"Checksum mismatch for {url}")
        executable = Path(work) / destination.name
        with executable.open("wb") as output:
            if url.endswith(".zip"):
                with zipfile.ZipFile(archive) as bundle, bundle.open(member) as binary:
                    shutil.copyfileobj(binary, output)
            else:
                with tarfile.open(archive, "r:gz") as bundle:
                    entry = bundle.getmember(member)
                    if not entry.isfile():
                        raise RuntimeError(f"Expected a binary in {url}")
                    with bundle.extractfile(entry) as binary:
                        shutil.copyfileobj(binary, output)
        executable.chmod(0o755)
        executable.replace(destination)
    return destination


def bootstrap_uv(arch: str) -> str | Path:
    executable = shutil.which("uv")
    if executable:
        try:
            installed = subprocess.check_output([executable, "--version"], text=True, timeout=10).split()[1]
            if tuple(map(int, installed.split("."))) >= tuple(map(int, UV_VERSION.split("."))):
                return executable
        except (OSError, subprocess.SubprocessError, ValueError, IndexError):
            pass
    target = f"uv-{arch}-unknown-linux-gnu"
    url = f"https://github.com/astral-sh/uv/releases/download/{UV_VERSION}/{target}.tar.gz"
    return install_binary(url, UV_HASHES[arch], f"{target}/uv", CACHE / f"uv-{UV_VERSION}" / "uv")


def bootstrap_godot(arch: str, configured: str | None) -> str | Path:
    if configured:
        executable = find_godot(configured)
        if not executable:
            raise RuntimeError(f"Godot executable not found: {configured}")
        return executable
    arch = "arm64" if arch == "aarch64" else arch
    member = f"Godot_v{GODOT_VERSION}-stable_linux.{arch}"
    fallback = CACHE / f"godot-{GODOT_VERSION}" / "godot"
    for candidate in (VENV / "bin/godot", fallback, shutil.which("godot"), shutil.which("godot4")):
        if not candidate or not os.access(candidate, os.X_OK):
            continue
        try:
            if godot_version(candidate).startswith(f"{GODOT_VERSION}.stable."):
                return candidate
        except (OSError, subprocess.SubprocessError):
            continue
    url = f"https://github.com/godotengine/godot-builds/releases/download/{GODOT_VERSION}-stable/{member}.zip"
    return install_binary(url, GODOT_HASHES[arch], member, fallback)


def main() -> int:
    if sys.version_info < (3, 10):
        raise RuntimeError("Angela's first-time setup needs Python 3.10 or newer.")
    args = sys.argv[1:]
    if "-h" in args or "--help" in args:
        from apps.desktop.launcher import main as launcher_main

        return launcher_main(["--help"])

    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--setup-only", action="store_true")
    parser.add_argument("--godot")
    options, desktop_args = parser.parse_known_args(args)
    arch = platform.machine()
    if sys.platform != "linux" or arch not in UV_HASHES:
        raise RuntimeError("./start supports Linux on x86-64 and ARM64.")
    godot = bootstrap_godot(arch, options.godot or os.getenv("GODOT_BIN"))
    if not godot_version(godot).startswith(f"{GODOT_VERSION}.stable."):
        raise RuntimeError(f"Angela requires Godot {GODOT_VERSION} stable: {godot}")
    uv = bootstrap_uv(arch)
    env = {**os.environ, "UV_PROJECT_ENVIRONMENT": str(VENV)}
    env.setdefault("UV_CACHE_DIR", str(CACHE / "uv-cache"))
    env.setdefault("UV_PYTHON_INSTALL_DIR", str(CACHE / "python"))
    subprocess.run([uv, "sync", "--locked", "--inexact", "--python", "3.12"], cwd=ROOT, env=env, check=True)
    if options.setup_only:
        return 0
    python = VENV / "bin/python"
    os.execv(python, [str(python), "-m", "apps.desktop.launcher", "--godot", str(godot), *desktop_args])


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except subprocess.CalledProcessError as error:
        raise SystemExit(f"Angela setup failed with exit code {error.returncode}.")
    except (OSError, RuntimeError, subprocess.TimeoutExpired, zipfile.BadZipFile, tarfile.TarError) as error:
        raise SystemExit(f"Angela setup failed: {error}")
