"""Construct the host-selected process environment for a registered tool."""
from dataclasses import dataclass

from .policy_engine import Command


IMAGE = "localhost/angela-tool-sandbox:0.0.1"


@dataclass(frozen=True, slots=True)
class Invocation:
    argv: tuple[str, ...]
    timeout: int


def invocation(command: Command) -> Invocation:
    if command.sandbox == "local":
        return Invocation(command.argv, timeout=3)
    if command.sandbox == "container":
        return Invocation((
            "/usr/bin/podman", "run", "--rm", "--pull=never", "--network=none",
            "--read-only", "--read-only-tmpfs=false", "--cap-drop=all",
            "--security-opt=no-new-privileges", "--user=65534:65534", "--pids-limit=16",
            "--memory=32m", "--timeout=3", IMAGE, *command.argv,
        ), timeout=15)
    raise ValueError("Unknown tool sandbox")
