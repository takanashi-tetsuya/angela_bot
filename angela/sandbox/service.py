"""Commands and file writes in the sandbox, reviewed by Guardian or by the owner."""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from angela.domain import ToolResult

from .approvals import Approval, ApprovalStore
from .guardian import Assessment, Guardian
from .podman import PodmanRunner, RunResult

log = logging.getLogger(__name__)

MAX_FILE_BYTES = 512 * 1024


@dataclass(frozen=True, slots=True)
class Outcome:
    status: str  # "ok" | "error" | "denied"
    output: str
    exit_code: int | None = None


ApprovalListener = Callable[[Approval], Awaitable[None]]


class Workspace:
    """Host-side access to the sandbox workspace, refusing anything outside it."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()

    def resolve(self, relative: str) -> Path:
        candidate = (self.root / relative.lstrip("/").removeprefix("workspace/")).resolve()
        if candidate != self.root and not candidate.is_relative_to(self.root):
            raise ValueError("path is outside the workspace")
        return candidate

    def write(self, relative: str, content: str) -> str:
        data = content.encode()
        if len(data) > MAX_FILE_BYTES:
            raise ValueError("file is too large")
        path = self.resolve(relative)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return f"wrote {len(data)} bytes to /workspace/{path.relative_to(self.root)}"

    def read(self, relative: str) -> str:
        path = self.resolve(relative)
        if path.is_dir():
            entries = sorted(p.name + ("/" if p.is_dir() else "") for p in path.iterdir())
            return "\n".join(entries) or "(empty directory)"
        data = path.read_bytes()[:MAX_FILE_BYTES]
        return data.decode(errors="replace")


class Sandbox:
    def __init__(self, runner: PodmanRunner, guardian: Guardian, approvals: ApprovalStore, workspace: Workspace) -> None:
        self.runner = runner
        self.guardian = guardian
        self.approvals = approvals
        self.workspace = workspace
        self.listeners: list[ApprovalListener] = []

    async def request(self, tool: str, arguments: dict[str, Any], *, reason: str, owner_request: str) -> ToolResult:
        assessment = await self.guardian.review({"tool": tool, "reason": reason, **arguments}, owner_request)
        if assessment is not None and assessment.allowed:
            outcome = await self.perform(tool, arguments)
            return ToolResult(_observation(outcome), extra={"status": outcome.status})
        approval = self.approvals.create(tool, arguments, reason, _review_text(assessment))
        for listener in self.listeners:
            try:
                await listener(approval)
            except Exception:  # noqa: BLE001 - a broken surface must not lose the request
                log.exception("approval listener failed")
        return ToolResult(
            f"waiting for the owner's approval (request {approval.id}); the reviewer said: {approval.review}. "
            f"The owner can answer with /approve {approval.id} or /deny {approval.id}.",
            pending_approval=approval.id)

    async def decide(self, approval_id: str, approved: bool) -> tuple[Approval, Outcome] | None:
        approval = self.approvals.claim(approval_id, approved)
        if approval is None:
            return None
        if not approved:
            outcome = Outcome("denied", "the owner declined")
        else:
            outcome = await self.perform(approval.tool, approval.arguments)
        self.approvals.record_result(approval.id, outcome.output[:4000])
        return approval, outcome

    async def perform(self, tool: str, arguments: dict[str, Any]) -> Outcome:
        try:
            if tool == "run_command":
                if not self.runner.available():
                    return Outcome("error", "podman is not installed")
                result: RunResult = await self.runner.run(str(arguments["command"]))
                if result.timed_out:
                    return Outcome("error", "timed out\n" + result.output)
                return Outcome("ok" if result.ok else "error", result.output, result.exit_code)
            if tool == "write_file":
                return Outcome("ok", self.workspace.write(str(arguments["path"]), str(arguments["content"])))
        except (OSError, ValueError) as exc:
            return Outcome("error", str(exc))
        return Outcome("error", f"unknown sandbox tool {tool}")


def _review_text(assessment: Assessment | None) -> str:
    if assessment is None:
        return "automatic review was unavailable"
    return f"{assessment.risk_level} risk: {assessment.rationale or 'denied'}"


def _observation(outcome: Outcome) -> str:
    code = f" (exit code {outcome.exit_code})" if outcome.exit_code is not None else ""
    return f"{outcome.status}{code}\n{outcome.output}"
