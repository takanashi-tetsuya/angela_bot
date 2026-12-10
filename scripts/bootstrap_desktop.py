"""Set up the source checkout and launch the desktop or messaging bot."""
from __future__ import annotations

import argparse
import hashlib
import json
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

from apps.desktop.launcher import find_godot, godot_version
from packages.protocol.bootstrap_assets import GODOT_HASHES, GODOT_VERSION, UV_HASHES, UV_VERSION


ROOT = Path(__file__).resolve().parents[1]
VENV = ROOT / ".venv"
CACHE = ROOT / ".cache" / "bootstrap"


def install_binary(url: str, sha256: str, member: str, destination: Path) -> Path:
    if os.access(destination, os.X_OK):
        return destination
    if os.getenv("ANGELA_SETUP_OFFLINE") == "1":
        raise RuntimeError(f"Offline setup is missing {destination}")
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


def desktop_platforms_requested(args) -> bool:
    """Never connect messaging platforms for offline previews or setup-only runs."""
    return not any(flag in args for flag in (
        "--no-bot", "--attach-core", "--mock", "--standalone", "--playground", "--headless", "--setup-only", "--vision-only",
    ))


def configured_adapters(python):
    # Load the configuration in a separate interpreter: no platform credentials or
    # bot-specific environment variables are copied into the desktop process.
    probe = (
        "import json\n"
        "from services.core.chatbot.settings import load_environment\n"
        "from services.core.chatbot.adapter_registry import enabled_adapters\n"
        "load_environment()\n"
        "specs = enabled_adapters()\n"
        "print(json.dumps({'enabled': [s.name for s in specs], "
        "'extras': [s.name.replace('_', '-') for s in specs if s.requires_extra]}))\n"
    )
    return json.loads(subprocess.check_output([python, "-c", probe], cwd=ROOT, text=True))


def main() -> int:
    if sys.version_info < (3, 10):
        raise RuntimeError("Angela's first-time setup needs Python 3.10 or newer.")
    args = sys.argv[1:]
    if "--offline" in args:
        args.remove("--offline")
        os.environ.update(ANGELA_SETUP_OFFLINE="1", UV_OFFLINE="1")
    bot = "--bot" in args
    if bot:
        from services.core.chatbot.__main__ import argument_parser

        args.remove("--bot")
        argument_parser(prog="./start --bot").parse_args(args)
    elif "-h" in args or "--help" in args:
        from apps.desktop.launcher import main as launcher_main

        return launcher_main(["--help"])

    arch = platform.machine()
    if sys.platform != "linux" or arch not in UV_HASHES:
        raise RuntimeError("./start supports Linux on x86-64 and ARM64.")
    if bot:
        entrypoint = ["services.core.chatbot", *args]
    else:
        parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
        parser.add_argument("--godot")
        options, desktop_args = parser.parse_known_args(args)
        godot = bootstrap_godot(arch, options.godot or os.getenv("GODOT_BIN"))
        if not godot_version(godot).startswith(f"{GODOT_VERSION}.stable."):
            raise RuntimeError(f"Angela requires Godot {GODOT_VERSION} stable: {godot}")
        entrypoint = ["scripts.bootstrap_media", "--godot", str(godot), *desktop_args]

    uv = bootstrap_uv(arch)
    env = {**os.environ, "UV_PROJECT_ENVIRONMENT": str(VENV)}
    env.setdefault("UV_CACHE_DIR", str(CACHE / "uv-cache"))
    env.setdefault("UV_PYTHON_INSTALL_DIR", str(CACHE / "python"))
    sync_args = [uv, "sync", "--locked", "--inexact", "--python", "3.12"]
    subprocess.run(sync_args, cwd=ROOT, env=env, check=True)
    python = VENV / "bin/python"
    if bot or desktop_platforms_requested(args):
        platforms = configured_adapters(python)
        extras = platforms["extras"]
        if extras:
            subprocess.run([*sync_args, *(arg for extra in extras for arg in ("--extra", extra))],
                           cwd=ROOT, env=env, check=True)
        if not bot and platforms["enabled"]:
            entrypoint.append("--start-configured-bot")
    os.execv(python, [str(python), "-m", *entrypoint])


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except subprocess.CalledProcessError as error:
        raise SystemExit(f"Angela setup failed with exit code {error.returncode}.")
    except (OSError, RuntimeError, subprocess.TimeoutExpired, zipfile.BadZipFile, tarfile.TarError) as error:
        raise SystemExit(f"Angela setup failed: {error}")
