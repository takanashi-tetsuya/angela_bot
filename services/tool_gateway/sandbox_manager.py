"""Construct rootless Podman invocations with fixed resource and authority limits."""
from dataclasses import dataclass
import os
from pathlib import Path
import pwd

from .policy_engine import Command, DIAGNOSTICS

IMAGE = "localhost/angela-tool-sandbox:m4"
PODMAN = "/usr/bin/podman"


@dataclass(frozen=True, slots=True)
class Invocation:
    argv: tuple[str, ...]
    timeout: int


def podman_environment() -> dict[str, str]:
    uid = os.getuid()
    if uid == 0:
        raise PermissionError("Rootless Podman requires an unprivileged host account")
    return {"LC_ALL": "C", "PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": pwd.getpwuid(uid).pw_dir,
            "XDG_RUNTIME_DIR": str(Path("/run/user") / str(uid))}


def invocation(command: Command, *, container_name: str | None = None, codex: str | None = None) -> Invocation:
    if command.name in DIAGNOSTICS and command.sandbox == "local":
        return Invocation(command.argv, timeout=3)
    if command.sandbox != "container":
        raise ValueError("Expected a registered container operation")
    argv = [PODMAN, "run", "--rm", "--pull=never", "--network=none", "--http-proxy=false",
            "--no-hosts", "--read-only", "--read-only-tmpfs=false", "--cap-drop=all",
            "--security-opt=no-new-privileges", "--user=65534:65534", "--pid=private", "--ipc=private",
            "--pids-limit=32", "--cpus=1", "--memory=128m", "--memory-swap=128m",
            "--ulimit=nofile=64:64", "--timeout=12", "--log-driver=none", "--workdir=/work",
            "--tmpfs=/work:rw,noexec,nosuid,nodev,size=16m,mode=1777"]
    if container_name:
        argv.extend(("--name", container_name))
    if not codex or not Path(codex).is_absolute() or "," in codex:
        raise ValueError("An absolute, release-verified Codex binary is required")
    helper = "/usr/local/bin/codex-linux-sandbox"
    argv.extend((f"--mount=type=bind,src={codex},dst={helper},ro=true", "--interactive", IMAGE,
                 helper, "--sandbox-policy-cwd", "/work", "--permission-profile",
                 '{"type":"external","network":"restricted"}', "--"))
    if command.name == "run_tests":
        argv.extend(("/usr/local/bin/python", "-I", "-B", "/opt/angela/run_tests.py"))
    elif command.name in DIAGNOSTICS:
        argv.extend(command.argv)
    else:
        raise ValueError("Operation is not registered in the sandbox")
    return Invocation(tuple(argv), timeout=20)
