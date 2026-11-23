"""Lease a loopback Guardian model for one review when the operator has configured it."""
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import tempfile
from time import monotonic, sleep
import tomllib

import httpx

from packages.protocol.contracts.paths import application_home


def _settings(path: Path) -> tuple[Path, Path, int] | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_size > 4096):
            raise PermissionError("Guardian settings must be a private regular file")
        cfg = tomllib.load(file)
    if cfg.keys() != {"server", "model", "gpu_layers"}:
        raise ValueError("Expected explicit Guardian server, model and GPU layer count")
    if not all(isinstance(cfg[key], str) and Path(cfg[key]).is_absolute() for key in ("server", "model")):
        raise ValueError("Guardian model and server paths must be absolute")
    binary = Path(cfg["server"]).resolve(strict=True)
    model = Path(cfg["model"]).resolve(strict=True)
    layers = cfg["gpu_layers"]
    if binary.name != "llama-server" or not binary.is_file() or not os.access(binary, os.X_OK):
        raise ValueError("Expected an executable llama-server")
    if not model.is_file() or model.suffix != ".gguf" or type(layers) is not int or not 0 <= layers <= 256:
        raise ValueError("Expected a local GGUF and 0–256 offload layers")
    return binary, model, layers


def _owns_listener(pid: int, port: int) -> bool:
    # A successful HTTP probe alone could belong to a different app that won a port race.
    endpoint = f"0100007F:{port:04X}"
    process = Path("/proc") / str(pid)
    for row in (process / "net/tcp").read_text().splitlines()[1:]:
        fields = row.split()
        if fields[1] == endpoint and fields[3] == "0A":
            target = f"socket:[{fields[9]}]"
            for fd in (process / "fd").iterdir():
                try:
                    if os.readlink(fd) == target:
                        return True
                except FileNotFoundError:
                    continue
    return False


def _wait_ready(proc, port):
    deadline = monotonic() + 40
    with httpx.Client(trust_env=False, follow_redirects=False, timeout=0.5) as client:
        while monotonic() < deadline:
            if proc.poll() is not None:
                raise OSError("Local Guardian server exited before review")
            if _owns_listener(proc.pid, port):
                try:
                    if client.get(f"http://127.0.0.1:{port}/health").status_code == 200:
                        return
                except httpx.HTTPError:
                    pass
            sleep(0.12)
    raise TimeoutError("Local Guardian model did not become ready")


@contextmanager
def review_endpoint():
    port_text = os.getenv("ANGELA_GUARDIAN_PORT")
    if port_text is not None:
        port = int(port_text)
        if not 1 <= port <= 65535:
            raise ValueError("Invalid Guardian port")
        yield port
        return

    directory = application_home() / "data/models/guardian"
    settings = _settings(directory / "local.toml")
    if settings is None:
        yield None
        return
    binary, model, layers = settings
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    lock = os.open(directory / ".review.lock", flags, 0o600)
    try:
        info = os.fstat(lock)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_nlink != 1:
            raise PermissionError("Unsafe Guardian lock")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with tempfile.TemporaryDirectory(prefix="angela-review-") as work:
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                port = listener.getsockname()[1]
            # Arm the Linux parent-death signal, then check that the parent survived
            # the interval between fork and setpriv. Exec retains that death signal.
            parent_check = "import os,sys;os.getppid()==int(sys.argv[1]) and os.execv(sys.argv[2],sys.argv[2:])"
            args = ["/usr/bin/setpriv", "--pdeathsig=KILL", sys.executable, "-I", "-S", "-c", parent_check,
                    str(os.getpid()), str(binary), "--host", "127.0.0.1", "--port", str(port), "-m", str(model),
                    "-ngl", str(layers), "-c", "8192", "-np", "1", "-a", "local", "--no-webui", "--reasoning", "off"]
            proc = subprocess.Popen(args, env={"PATH": os.defpath, "HOME": work, "LC_ALL": "C.UTF-8", "HF_HUB_OFFLINE": "1"},
                                    cwd=work, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                _wait_ready(proc, port)
                yield port
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
    finally:
        os.close(lock)
