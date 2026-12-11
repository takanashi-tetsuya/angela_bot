"""Regression checks for the optional Guardian policy contract."""
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock

import httpx
import pytest

from services.tool_gateway import codex_guard
from services.tool_gateway.codex_guard import review_command
from services.tool_gateway.policy_engine import load_policy


def test_bad_reviewer_configuration_fails_closed(monkeypatch, tmp_path):
    monkeypatch.setenv("ANGELA_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text('schema_version = 1\n[models]\nprofile = "missing.toml"\n')
    cmd = load_policy().command("write_file", {"path":"sample.txt", "content":"hello"})
    assert review_command(cmd) is False


def test_review_request_uses_shared_model_and_authentication(monkeypatch, tmp_path):
    monkeypatch.setenv("ANGELA_HOME", str(tmp_path))
    monkeypatch.delenv("REVIEW_TEST_KEY", raising=False)
    (tmp_path / ".env").write_text("REVIEW_TEST_KEY=fixture-key\n")
    (tmp_path / "config.toml").write_text('schema_version = 1\n[models]\nprofile = "shared.toml"\n')
    (tmp_path / "shared.toml").write_text('''
[providers.local]
protocol = "openai"
base_url = "http://127.0.0.1:8081/v1"
api_key_env = "REVIEW_TEST_KEY"
[engines.chat]
provider = "local"
model = "shared-local"
''')
    monkeypatch.setattr(codex_guard, "_executable", lambda *_: "/guardian-fixture")
    monkeypatch.setattr(codex_guard.subprocess, "check_output", Mock(side_effect=["policy", "{}"]))
    monkeypatch.setattr(codex_guard.subprocess, "run", Mock(return_value=Mock(stdout='{"outcome":"allow","risk_level":"low"}')))

    def model_response(request):
        assert str(request.url) == "http://127.0.0.1:8081/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer fixture-key"
        payload = json.loads(request.content)
        assert payload["model"] == "shared-local"
        assert payload["response_format"]["type"] == "json_schema"
        assert '"argv": ["pwd"]' in payload["messages"][1]["content"]
        assert "private history" not in str(payload)
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    client = httpx.Client
    monkeypatch.setattr(codex_guard.httpx, "Client", lambda **options: client(
        transport=httpx.MockTransport(model_response), **options))
    assert codex_guard.review_sandbox_request({"argv": ["pwd"], "conversation_history": "private history"}).outcome == "allowed"


@pytest.mark.skipif(os.getenv("ANGELA_TEST_CODEX") != "1", reason="requires compiled upstream Guardian parser")
def test_original_guardian_contract_and_deny_outcome():
    binary = Path(sys.executable).parent / "angela-guardian"
    schema = json.loads(subprocess.check_output([binary, "schema"]))
    assert schema["properties"]["outcome"]["enum"] == ["allow", "deny"]
    run = subprocess.run([binary, "parse"], input=b'{"outcome":"deny"}', capture_output=True, check=True)
    assert json.loads(run.stdout)["risk_level"] == "high"
    assert subprocess.run([binary, "parse"], input=b"execute", capture_output=True).returncode != 0
