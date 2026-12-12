"""Tools that let Angela run commands and write files in her sandbox."""
from __future__ import annotations

from angela.domain import ToolResult
from angela.tools.base import Tool, ToolContext, params

from .service import Sandbox


def sandbox_tools(sandbox: Sandbox) -> list[Tool]:
    async def run_command(args: dict, context: ToolContext) -> ToolResult:
        return await sandbox.request("run_command", {"command": str(args["command"])},
                                     reason=str(args.get("reason") or ""), owner_request=context.owner_request)

    async def write_file(args: dict, context: ToolContext) -> ToolResult:
        return await sandbox.request("write_file", {"path": str(args["path"]), "content": str(args["content"])},
                                     reason=str(args.get("reason") or ""), owner_request=context.owner_request)

    async def read_file(args: dict, _: ToolContext) -> ToolResult:
        try:
            return ToolResult(sandbox.workspace.read(str(args.get("path") or ".")))
        except (OSError, ValueError) as exc:
            return ToolResult(f"error: {exc}")

    reason = {"type": "string", "description": "Why the owner's request needs this."}
    return [
        Tool("run_command",
             "Run a shell command in your Linux sandbox container. /workspace persists between commands; "
             "nothing else does. Each command is reviewed for risk and may wait for the owner's approval.",
             params({"command": {"type": "string"}, "reason": reason}), run_command, background=False,
             side_effects=True),
        Tool("write_file", "Write a text file under /workspace in your sandbox. Reviewed like run_command.",
             params({"path": {"type": "string", "description": "Path relative to /workspace."},
                     "content": {"type": "string"}, "reason": reason}), write_file, background=False,
             side_effects=True),
        Tool("read_file", "Read a file, or list a directory, under /workspace.",
             params({"path": {"type": "string"}}, required=[]), read_file),
    ]
