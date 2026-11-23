from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
import subprocess
from unittest.mock import Mock

import pytest

from services.tool_gateway import GatewaySession, server
from services.tool_gateway.policy_engine import Command
from services.tool_gateway.sandbox_manager import IMAGE, invocation


@pytest.fixture
def gateway(tmp_path):
    return GatewaySession(audit_path=tmp_path / "audit.jsonl")


def issue(gateway, name="system_name"):
    event = gateway.request(name)
    assert event["type"] == "tool.approval_requested"
    assert event["payload"]["name"] == name
    return event["payload"]["request_id"]


def test_real_fixed_diagnostics_and_audit(gateway, tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    event = gateway.request("system_name")
    request_id = event["payload"]["request_id"]
    assert event["payload"]["argv"] == ["/usr/bin/uname", "-s"]
    event["payload"]["argv"].append("--all")  # The wire representation is a detached copy.
    assert gateway.decide(request_id, True) == {"type": "tool.result", "payload": {
        "name": "system_name", "request_id": request_id, "status": "ok", "output": os.uname().sysname,
    }}
    value = gateway.decide(issue(gateway, "utc_time"), True)["payload"]["output"]
    assert datetime.fromisoformat(value).tzinfo == timezone.utc
    audit = tmp_path / "audit.jsonl"
    rows = [json.loads(line) for line in audit.read_text().splitlines()]
    assert [row["action"] for row in rows] == ["approval_requested", "approved", "ok"] * 2
    assert all(set(row) == {"time", "action", "request_id", "name", "sandbox"} for row in rows)
    assert audit.stat().st_mode & 0o777 == 0o600


def test_denial_close_and_cross_session_handles(gateway, tmp_path, monkeypatch):
    execute = Mock()
    monkeypatch.setattr(server, "execute", execute)
    other = GatewaySession(audit_path=tmp_path / "audit.jsonl")
    request_id = issue(gateway)
    with pytest.raises(ValueError):
        other.decide(request_id, True)
    assert gateway.decide(request_id, False)["payload"]["status"] == "denied"
    with pytest.raises(ValueError):
        gateway.decide(request_id, True)
    pending = issue(gateway)
    gateway.close()
    gateway.close()
    with pytest.raises(ValueError):
        gateway.decide(pending, True)
    with pytest.raises(ValueError):
        issue(gateway)
    execute.assert_not_called()


def test_reject_expired_and_malformed_approval(tmp_path, monkeypatch):
    now = [5.0]
    gate = GatewaySession(audit_path=tmp_path / "audit.jsonl", clock=lambda: now[0])
    execute = Mock()
    monkeypatch.setattr(server, "execute", execute)
    request_id = issue(gate)
    with pytest.raises(ValueError):
        gate.decide(request_id, "yes")
    now[0] += 60
    with pytest.raises(ValueError, match="expired"):
        gate.decide(request_id, True)
    execute.assert_not_called()


def test_parallel_approval_executes_once(gateway, monkeypatch):
    execute = Mock(return_value="value")
    monkeypatch.setattr(server, "execute", execute)
    request_id = issue(gateway)
    def decide(_):
        try:
            return gateway.decide(request_id, True)["payload"]["status"]
        except ValueError:
            return "replay"
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(decide, range(8)))
    assert sorted(results) == ["ok"] + ["replay"] * 7
    execute.assert_called_once()


def test_invalid_input_does_not_enter_audit_log(gateway, tmp_path):
    sensitive = "not-a-command-with-private-text"
    with pytest.raises(ValueError):
        gateway.request(sensitive)
    with pytest.raises(ValueError):
        gateway.decide(sensitive, True)
    assert sensitive not in (tmp_path / "audit.jsonl").read_text()
    with pytest.raises(ValueError):
        Command("utc_time", ("/usr/bin/date", "--help"), "local")


def test_policy_revocation_and_unreadable_policy(tmp_path, monkeypatch):
    policy = tmp_path / "policy.yaml"
    policy.write_text("allowed_commands: [utc_time]\napproval_ttl_seconds: 30\nsandbox: local")
    gate = GatewaySession(policy_path=policy, audit_path=tmp_path / "audit.jsonl")
    first, second = issue(gate, "utc_time"), issue(gate, "utc_time")
    execute = Mock()
    monkeypatch.setattr(server, "execute", execute)
    policy.write_text("allowed_commands: []\napproval_ttl_seconds: 30\nsandbox: local")
    assert gate.decide(first, True)["payload"]["status"] == "denied"
    policy.unlink()
    assert gate.decide(second, True)["payload"]["status"] == "error"
    execute.assert_not_called()


def test_audit_failure_prevents_execution(tmp_path, monkeypatch):
    audit = tmp_path / "audit.jsonl"
    target = tmp_path / "outside"
    target.touch(mode=0o600)
    gate = GatewaySession(audit_path=audit)
    request_id = issue(gate)
    audit.unlink()
    audit.symlink_to(target)
    execute = Mock()
    monkeypatch.setattr(server, "execute", execute)
    with pytest.raises(OSError):
        gate.decide(request_id, True)
    execute.assert_not_called()
    assert not target.read_bytes()


def test_rootless_container_command_is_offline_and_never_falls_back(tmp_path, monkeypatch):
    policy = tmp_path / "policy.yaml"
    policy.write_text("allowed_commands: [utc_time]\napproval_ttl_seconds: 30\nsandbox: container")
    gateway = GatewaySession(policy_path=policy, audit_path=tmp_path / "audit.jsonl")
    launch = Mock(side_effect=subprocess.TimeoutExpired("/usr/bin/podman", 15))
    monkeypatch.setattr(subprocess, "run", launch)
    request_id = issue(gateway, "utc_time")
    assert gateway.decide(request_id, True)["payload"]["status"] == "error"
    launch.assert_called_once()
    call = launch.call_args
    argv = invocation(Command("utc_time", ("/usr/bin/date", "-u", "+%Y-%m-%dT%H:%M:%SZ"), "container")).argv
    assert call.args == (argv,)
    assert argv[:3] == ("/usr/bin/podman", "run", "--rm")
    assert {"--network=none", "--read-only", "--pull=never", "--cap-drop=all", "--user=65534:65534", IMAGE} <= set(argv)
    assert call.kwargs["stdin"] == subprocess.DEVNULL and call.kwargs["cwd"] == "/"
    assert call.kwargs["env"]["PATH"] == "/usr/sbin:/usr/bin:/sbin:/bin"
