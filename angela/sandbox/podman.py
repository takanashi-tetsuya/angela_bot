"""Run one shell command in a throwaway rootless Podman container."""
from __future__ import annotations

import asyncio
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path

from angela.config import SandboxConfig

MAX_OUTPUT_CHARS = 12_000


@dataclass(frozen=True, slots=True)
class RunResult:
    exit_code: int | None
    output: str
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


def _clip(text: str) -> str:
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    half = MAX_OUTPUT_CHARS // 2
    return text[:half] + f"\n…[{len(text) - MAX_OUTPUT_CHARS} characters omitted]…\n" + text[-half:]


class PodmanRunner:
    """Each command gets a fresh container; only the workspace directory persists."""

    def __init__(self, config: SandboxConfig, workspace: Path) -> None:
        self.config = config
        self.workspace = workspace

    def available(self) -> bool:
        return shutil.which(self.config.podman) is not None

    def argv(self, command: str, name: str) -> list[str]:
        return [
            self.config.podman, "run", "--rm", "--interactive=false", f"--name={name}",
            *([] if self.config.network else ["--network=none"]),
            "--userns=keep-id", "--cap-drop=all", "--security-opt=no-new-privileges",
            "--pids-limit=256", f"--memory={self.config.memory}", f"--cpus={self.config.cpus}",
            f"--volume={self.workspace}:/workspace:Z", "--workdir=/workspace",
            "--env=HOME=/workspace", self.config.image, "sh", "-c", command,
        ]

    async def run(self, command: str) -> RunResult:
        self.workspace.mkdir(parents=True, exist_ok=True)
        name = f"angela-{uuid.uuid4().hex[:12]}"
        process = await asyncio.create_subprocess_exec(
            *self.argv(command, name), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            output, _ = await asyncio.wait_for(process.communicate(), self.config.timeout_seconds)
        except TimeoutError:
            kill = await asyncio.create_subprocess_exec(self.config.podman, "kill", name,
                                                        stdout=asyncio.subprocess.DEVNULL,
                                                        stderr=asyncio.subprocess.DEVNULL)
            await kill.wait()
            process.kill()
            output, _ = await process.communicate()
            return RunResult(None, _clip(output.decode(errors="replace")), timed_out=True)
        return RunResult(process.returncode, _clip(output.decode(errors="replace")))
