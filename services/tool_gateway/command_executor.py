"""Run validated tool descriptions with bounded output and a scrubbed environment."""
from dataclasses import dataclass
from contextlib import suppress
from hashlib import sha256
import json
import os
import selectors
import signal
import subprocess
import sys
from time import monotonic
from uuid import uuid4

from .documentation_urls import documentation_url
from .issue_urls import public_issue_path
from .policy_engine import Command, DIAGNOSTICS
from .sandbox_manager import PODMAN, invocation, podman_environment
from .workspace import Workspace

MAX_OUTPUT = 4096


@dataclass(frozen=True)
class Outcome:
    output: str
    exit_code: int


def _run(argv, *, env, cwd, seconds, input_data=b"", include_stderr=True) -> Outcome:
    deadline = monotonic() + seconds
    output = bytearray()
    proc = subprocess.Popen(argv, env=env, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT if include_stderr else subprocess.DEVNULL, start_new_session=True, bufsize=0)
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            if input_data:
                selector.register(proc.stdin, selectors.EVENT_WRITE)
            else:
                proc.stdin.close()
            while selector.get_map():
                remaining = deadline - monotonic()
                if remaining <= 0:
                    return Outcome("Command exceeded its time limit", 124)
                for key, _ in selector.select(remaining):
                    if key.fileobj is proc.stdin:
                        try:
                            written = os.write(proc.stdin.fileno(), input_data[:4096])
                            input_data = input_data[written:]
                        except BrokenPipeError:
                            input_data = b""
                        if not input_data:
                            selector.unregister(proc.stdin)
                            proc.stdin.close()
                        continue
                    block = os.read(proc.stdout.fileno(), 4096)
                    if not block:
                        selector.unregister(proc.stdout)
                    else:
                        output.extend(block)
                        if len(output) > MAX_OUTPUT:
                            msg = output[:MAX_OUTPUT - 60].decode("utf-8", "replace")
                            return Outcome(msg + "\n[Command stopped at output limit]", 122)
        try:
            code = proc.wait(timeout=max(0, deadline - monotonic()))
        except subprocess.TimeoutExpired:
            return Outcome("Command exceeded its time limit", 124)
        return Outcome(output.decode("utf-8", "replace").rstrip("\n"), code)
    finally:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        proc.wait()
        proc.stdout.close()
        proc.stdin.close()


def _fetch(url: str) -> Outcome:
    url = documentation_url(url)
    # Bound DNS, TLS negotiation and streaming with one deadline. No proxy, cookies,
    # API keys or inherited desktop descriptors reach the network process.
    return _run((sys.executable, "-I", "-m", "services.tool_gateway.network_fetch", url),
                env={"PATH": os.defpath, "LC_ALL": "C.UTF-8"}, cwd="/", seconds=12, include_stderr=False)


def execute(command: Command, workspace: Workspace, *, read_limit: int = MAX_OUTPUT) -> Outcome:
    if command.name == "read_file":
        data = workspace.read(command.argv[1])
        if len(data) > read_limit:
            data = data[:read_limit - 24] + "\n[truncated]"
        return Outcome(data, 0)
    if command.name == "write_file":
        workspace.write(command.argv[1], command.argv[2], command.revision)
        receipt = f"Saved {command.argv[1]}"
        if command.revision != "new":
            receipt += f"; prior revision preserved: {command.revision}"
        return Outcome(receipt, 0)
    if command.name == "fetch_url":
        return _fetch(command.argv[1])
    if command.name == "fetch_issue":
        url = command.argv[1]
        public_issue_path(url)
        return _run((sys.executable, "-I", "-m", "services.tool_gateway.network_fetch", "--issue", url),
                    env={"PATH": os.defpath, "LC_ALL": "C.UTF-8"}, cwd="/", seconds=12, include_stderr=False)

    if command.sandbox == "local":
        if command.name not in DIAGNOSTICS or command.argv != DIAGNOSTICS[command.name]:
            raise ValueError("Unregistered host diagnostic")
        # Only the trusted read-only module runs on the host. It cannot receive
        # arbitrary command text, paths, environment overrides or arguments.
        outcome = _run((sys.executable, "-I", "-B", "-m", "services.tool_gateway.native_diagnostics", command.name),
                       env={"LC_ALL": "C", "PATH": os.defpath}, cwd="/", seconds=8, include_stderr=False)
        return outcome if outcome.exit_code == 0 else Outcome("Diagnostic unavailable", outcome.exit_code)

    env = podman_environment()
    if command.name in {"run_tests", "reviewed_run_test"}:
        paths = command.argv[3:]
        files = {path: workspace.read(path) for path in paths}
        if command.name == "reviewed_run_test" and sha256(files[paths[0]].encode()).hexdigest() != command.revision:
            raise ValueError("Registered test content changed after review")
        payload = json.dumps({"entry": paths[0], "files": files}, ensure_ascii=False).encode()
    else:
        payload = b""
    container = "angela-test-" + uuid4().hex
    process = invocation(command, container_name=container)
    completed = False
    try:
        result = _run(process.argv, env=env, cwd="/", seconds=process.timeout, input_data=payload)
        completed = result.exit_code not in (122, 124)
        return result
    finally:
        # The Podman monitor also enforces an independent lifetime if the service is interrupted.
        if not completed:
            with suppress(OSError, subprocess.TimeoutExpired):
                subprocess.run([PODMAN, "rm", "--force", "--ignore", container], env=env, cwd="/",
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=5)
