"""Execute a fixed argv after the gateway has consumed the operator's approval."""
import os
import pwd
from pathlib import Path
import subprocess

from .policy_engine import Command
from .sandbox_manager import invocation


def execute(command: Command) -> str:
    process = invocation(command)
    env = {"LC_ALL": "C"}
    if command.sandbox == "container":
        uid = os.getuid()
        env["HOME"] = pwd.getpwuid(uid).pw_dir
        env["PATH"] = "/usr/sbin:/usr/bin:/sbin:/bin"
        runtime = Path("/run/user") / str(uid)
        if runtime.is_dir():
            env["XDG_RUNTIME_DIR"] = str(runtime)
    completed = subprocess.run(
        process.argv, check=True, cwd="/", env=env, stdin=subprocess.DEVNULL,
        capture_output=True, encoding="utf-8", timeout=process.timeout,
    )
    return completed.stdout.rstrip("\n")
