"""Set up the source checkout and launch the desktop or messaging bot."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path
from urllib.request import urlopen

from .assets import GODOT_HASHES, GODOT_VERSION, UV_HASHES, UV_VERSION

ROOT = Path(__file__).resolve().parents[2]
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


def godot_version(path: str | Path) -> str:
    return subprocess.check_output([path, "--version"], text=True, timeout=10).strip()


def bootstrap_godot(arch: str, configured: str | None) -> str | Path:
    if configured:
        executable = shutil.which(configured)
        if not executable or not godot_version(executable).startswith(f"{GODOT_VERSION}.stable."):
            raise RuntimeError(f"Expected Godot {GODOT_VERSION} stable at {configured}")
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


def main() -> None:
    parser = argparse.ArgumentParser(prog="./start", description="Prepare and start Angela")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--bot", action="store_true", help="messaging platforms only")
    mode.add_argument("--console", action="store_true", help="talk in the terminal")
    parser.add_argument("--no-bot", action="store_true", help="skip all messaging platforms")
    parser.add_argument("--no-models", action="store_true", help="skip models and preview the desktop")
    parser.add_argument("--mock", action="store_true", help="preview the desktop without connecting to services")
    parser.add_argument("--headless", action="store_true", help="test the Godot project without a display")
    parser.add_argument("--quit-after", type=int, default=30, help="frames for the headless test")
    parser.add_argument("--experimental-microphone", action="store_true")
    parser.add_argument("--godot", default=os.getenv("GODOT_BIN"))
    parser.add_argument("--setup-only", action="store_true")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--offline", action="store_true", help="use cached installers and models only")
    opts = parser.parse_args()
    desktop = not opts.bot and not opts.console
    preview = opts.mock or opts.headless or (desktop and opts.no_models and not opts.setup_only)
    if (preview and not desktop) or (opts.bot and opts.no_bot) or opts.quit_after < 1:
        parser.error("incompatible options or invalid frame count")
    arch = platform.machine()
    if sys.version_info < (3, 10) or sys.platform != "linux" or arch not in UV_HASHES:
        parser.error("requires Python 3.10+ on Linux x86-64 or ARM64")
    if opts.offline:
        os.environ.update(ANGELA_SETUP_OFFLINE="1", UV_OFFLINE="1")
    os.environ.setdefault("UV_CACHE_DIR", str(CACHE / "uv-cache"))
    os.environ.setdefault("UV_PYTHON_INSTALL_DIR", str(CACHE / "python"))
    os.environ["UV_PROJECT_ENVIRONMENT"] = str(VENV)
    sync = [bootstrap_uv(arch), "sync", "--locked", "--inexact", "--python", "3.12"]
    python = VENV / "bin/python"
    # The system interpreter may predate tomllib. Use the project Python to inspect the configuration.
    subprocess.run(sync, check=True)
    probe = ("import json,tomllib; c=tomllib.load(open('config.toml','rb')); "
             "print(json.dumps({k:c.get(k,{}) for k in ('desktop','platforms')}))")
    config = json.loads(subprocess.check_output([python, "-c", probe])) if Path("config.toml").exists() else {}
    extras = ["desktop", "perception"] if desktop else []
    if not (preview or opts.no_bot):
        extras.extend(name.replace("_", "-") for name in config.get("platforms", {}).get("enabled", []))
    if extras:
        subprocess.run([*sync, *("--extra=" + extra for extra in extras)], check=True)
    if desktop:
        explicit = opts.godot or config.get("desktop", {}).get("godot")
        godot = bootstrap_godot(arch, None if explicit == "godot" else explicit)
        os.environ["GODOT_BIN"] = str(Path(godot).resolve())
    os.execv(python, [str(python), "-m", "angela.local.launch", json.dumps(vars(opts))])


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, zipfile.BadZipFile, tarfile.TarError) as exc:
        raise SystemExit(f"Angela setup failed: {exc}") from None
