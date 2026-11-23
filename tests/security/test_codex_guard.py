"""Regression checks for the actual native sandbox and Guardian policy contract."""
import json
import os
from pathlib import Path
import tempfile
import subprocess
import sys

import pytest

from services.tool_gateway.codex_guard import sandbox_argv, review_command
from services.tool_gateway.policy_engine import load_policy


def test_bad_reviewer_configuration_fails_closed(monkeypatch):
    monkeypatch.setenv("ANGELA_GUARDIAN_PORT", "bad")
    cmd = load_policy().command("write_file", {"path":"sample.txt", "content":"hello"})
    assert review_command(cmd) is False


@pytest.mark.skipif(os.getenv("ANGELA_TEST_CODEX") != "1", reason="requires matching upstream Codex and native sandbox")
def test_native_diagnostics_hide_ungranted_files(tmp_path):
    private = tmp_path / "outside.txt"
    private.write_text("private")
    with tempfile.TemporaryDirectory() as path:
        root = Path(path)
        env = {"HOME": path, "CODEX_HOME":path, "PATH":os.defpath}
        for args, expected in [(("/usr/bin/uname", "-s"), 0), (("/usr/bin/test", "-r", str(private)), 1)]:
            ran = subprocess.run(sandbox_argv(args, root), cwd=root, env=env, capture_output=True, timeout=8)
            assert ran.returncode == expected, ran.stderr


@pytest.mark.skipif(os.getenv("ANGELA_TEST_CODEX") != "1", reason="requires compiled upstream Guardian parser")
def test_original_guardian_contract_and_deny_outcome():
    binary = Path(sys.executable).parent / "angela-guardian"
    schema = json.loads(subprocess.check_output([binary, "schema"]))
    assert schema["properties"]["outcome"]["enum"] == ["allow", "deny"]
    run = subprocess.run([binary, "parse"], input=b'{"outcome":"deny"}', capture_output=True, check=True)
    assert json.loads(run.stdout)["risk_level"] == "high"
    assert subprocess.run([binary, "parse"], input=b"execute", capture_output=True).returncode != 0
