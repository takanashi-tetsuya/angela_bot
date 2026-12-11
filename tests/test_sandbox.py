from pathlib import Path

import pytest

from angela.config import SandboxConfig
from angela.domain import Identity, Inbound
from angela.llm import LLMError
from angela.sandbox.guardian import build_policy
from angela.sandbox.podman import PodmanRunner, RunResult
from angela.sandbox.service import Workspace

from .conftest import FakeLLM, RecordingChannel, call, make_config, respond
from .helpers import build_app

OWNER = Identity("telegram", "42")


class FakeRunner(PodmanRunner):
    def __init__(self, config, workspace):
        super().__init__(config, workspace)
        self.commands = []

    def available(self) -> bool:
        return True

    async def run(self, command: str) -> RunResult:
        self.commands.append(command)
        return RunResult(0, "hello\n")


def sandbox_app(tmp_path, llm, memory):
    config = make_config(tmp_path, sandbox={"enabled": True})
    app = build_app(config, llm, memory)
    sandbox = app.assistant.s.sandbox
    sandbox.runner = FakeRunner(config.sandbox, sandbox.workspace.root)
    return app, sandbox


async def test_guardian_allow_runs_the_command(tmp_path, memory):
    llm = FakeLLM(call("run_command", command="echo hello", reason="owner asked"), {"outcome": "allow"},
                  respond("できた"))
    app, sandbox = sandbox_app(tmp_path, llm, memory)
    await app.assistant.handle(Inbound(OWNER, "run echo hello"), RecordingChannel())
    assert sandbox.runner.commands == ["echo hello"]
    review = llm.requests[1]
    assert review["task"] == "guardian" and "run echo hello" in review["messages"][1]["content"]
    assert "hello" in llm.requests[2]["messages"][-1]["content"]


async def test_denied_action_waits_for_the_owner(tmp_path, memory):
    llm = FakeLLM(call("run_command", command="rm -rf /workspace", reason=""),
                  {"outcome": "deny", "risk_level": "high", "rationale": "deletes everything"}, respond("確認してね"))
    app, sandbox = sandbox_app(tmp_path, llm, memory)
    notified = []

    async def listener(approval):
        notified.append(approval)

    sandbox.listeners.append(listener)
    channel = RecordingChannel()
    await app.assistant.handle(Inbound(OWNER, "clean up"), channel)
    assert sandbox.runner.commands == []
    [approval] = sandbox.approvals.pending()
    assert notified == [approval] and approval.review.startswith("high risk")
    await app.assistant.handle(Inbound(OWNER, f"/approve {approval.id}"), channel)
    assert sandbox.runner.commands == ["rm -rf /workspace"]
    assert channel.sent[-1].startswith("できたよ")
    await app.assistant.handle(Inbound(OWNER, f"/approve {approval.id}"), channel)
    assert sandbox.runner.commands == ["rm -rf /workspace"]


async def test_unavailable_reviewer_fails_closed(tmp_path, memory):
    llm = FakeLLM(call("write_file", path="a.txt", content="x", reason=""), LLMError("down"), respond("待ってね"))
    app, sandbox = sandbox_app(tmp_path, llm, memory)
    await app.assistant.handle(Inbound(OWNER, "write a.txt"), RecordingChannel())
    assert sandbox.approvals.pending()[0].review == "automatic review was unavailable"
    assert not (sandbox.workspace.root / "a.txt").exists()


def test_workspace_refuses_escapes(tmp_path: Path):
    workspace = Workspace(tmp_path / "ws")
    (tmp_path / "ws").mkdir()
    workspace.write("/workspace/notes/a.txt", "hi")
    assert workspace.read("notes/a.txt") == "hi"
    with pytest.raises(ValueError):
        workspace.resolve("../outside")
    (tmp_path / "ws" / "link").symlink_to(tmp_path)
    with pytest.raises(ValueError):
        workspace.resolve("link/secret")


def test_podman_command_is_isolated(tmp_path):
    argv = PodmanRunner(SandboxConfig(), tmp_path).argv("ls", "angela-x")
    assert "--network=none" in argv and "--cap-drop=all" in argv
    assert f"--volume={tmp_path}:/workspace:Z" in argv
    assert argv[-3:] == ["sh", "-c", "ls"]
    with_network = PodmanRunner(SandboxConfig(network=True), tmp_path).argv("ls", "angela-x")
    assert not any(part.startswith("--network") for part in with_network)


def test_guardian_policy_is_filled(config):
    policy = build_policy(config.sandbox)
    assert "{{" not in policy
    assert "Angela Environment" in policy and '{"outcome":"allow"}' in policy
