"""Production task IPC authorization, crash recovery and execution identity regressions."""
from concurrent.futures import ThreadPoolExecutor
import json
import subprocess
import sys
from threading import Event
import time
from unittest.mock import Mock

import pytest

from services.tool_gateway.command_executor import Outcome
from services.tool_gateway.network_fetch import fetch_issue
from services.tool_gateway.task_client import TaskGatewayAdmin, TaskGatewayClient
from services.tool_gateway.task_execution import ScopedGateway


def grant(name, arguments, standing=False):
    return {"name": name, "arguments": arguments, "standing": standing}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("ANGELA_HOME", str(tmp_path))
    monkeypatch.delenv("ANGELA_GUARDIAN_PORT", raising=False)
    (tmp_path / "tool_workspace").mkdir(mode=0o700)
    return tmp_path


def test_fixed_worker_capability_rejects_other_tasks_and_control_methods(home):
    admin = TaskGatewayAdmin()
    worker = TaskGatewayClient("a")
    other = TaskGatewayClient("b")
    expires = time.time() + 100
    path = {"path": "shared.txt"}
    (home / "tool_workspace/shared.txt").write_text("private to b")
    try:
        admin.register("a", [], expires)
        admin.register("b", [grant("read_file", path)], expires)
        b = other.run("b", "execution-b", "read_file", path)
        assert b["payload"]["output"] == "private to b"
        for method, fields in (
            ("register", {"task_id": "a", "grants": [grant("read_file", path)], "expires_at": expires}),
            ("revoke", {"task_id": "b"}),
            ("decide", {"task_id": "a", "execution_id": "x", "request_id": "x", "approved": True}),
            ("resume", {"task_id": "a"}),
        ):
            with pytest.raises(ValueError):
                worker._pipe.call(method, **fields)
        for attempt in (
            lambda: worker.run("b", "other-id", "read_file", path),
            lambda: worker.run("a", "other-id", "read_file", path),
            lambda: worker.receipt("b", "execution-b"),
            lambda: worker.receipt("a", "execution-b"),
        ):
            with pytest.raises(ValueError):
                attempt()
        admin.revoke("b")
        admin.register("b", [grant("read_file", path)], expires)
        assert admin.inspect("b", "execution-b") == b
        with pytest.raises(ValueError):
            other._pipe.call("inspect", task_id="b", execution_id="execution-b")
        with pytest.raises(ValueError):
            other.run("b", "new-id", "read_file", path)
    finally:
        worker.close()
        other.close()
        admin.close()


def test_pending_and_decisions_survive_worker_and_operator_restarts(home):
    args = {"path": "demo.py", "content": "print(1)"}
    admin = TaskGatewayAdmin()
    worker = TaskGatewayClient("a")
    try:
        admin.register("a", [grant("write_file", args)], time.time() + 90)
        with pytest.raises(ValueError):
            worker.run("a", "first", "write_file", {**args, "content":"other"})
        preview = worker.run("a", "first", "write_file", args)
        assert preview["type"] == "tool.approval_requested"
        assert not (home / "tool_workspace/demo.py").exists()
        preview_id = preview["payload"]["request_id"]
        worker.close()
        admin.close()
        worker, admin = TaskGatewayClient("a"), TaskGatewayAdmin()
        assert worker.receipt("a", "first") == preview
        assert worker.run("a", "first", "write_file", args) == preview
        with pytest.raises(ValueError):
            admin.decide("b", "first", preview_id, True)
        with pytest.raises(ValueError):
            admin.decide("a", "other", preview_id, True)
        result = admin.decide("a", "first", preview_id, True)
        assert result["payload"]["status"] == "ok"
        target = home / "tool_workspace/demo.py"
        assert target.read_text() == args["content"]
        target.write_text("subsequent human edit")
        assert admin.decide("a", "first", preview_id, True) == result
        assert worker.run("a", "first", "write_file", args) == result
        assert worker.receipt("a", "first") == result
        assert target.read_text() == "subsequent human edit"
        records = [json.loads(line) for line in (home / "logs/tool_gateway.jsonl").read_text().splitlines()]
        assert {r["task_id"] for r in records} == {"a"}
        assert {r["execution_id"] for r in records} == {"first"}
        assert sum(r["action"] == "approved" for r in records) == 1
    finally:
        worker.close()
        admin.close()


def test_expiry_suspension_revoke_and_review_fail_closed(home):
    now = [1000]
    review = Mock(return_value="allowed")
    gate = ScopedGateway(home, clock=lambda: now[0], reviewer=review)
    args = {"path": "new.txt", "content": "sample"}
    scope = [grant("write_file", {"path": "new.txt"})]
    with pytest.raises(ValueError):
        gate.register("a", [grant("write_file", args, True)], 1300)
    gate.register("a", scope, 1300)
    with pytest.raises(ValueError):
        gate.register("a", [*scope, grant("system_name", {})], 1300)
    with pytest.raises(ValueError):
        gate.register("a", scope, 1301)
    preview = gate.run("a", "1", "write_file", args)["payload"]
    gate.suspend("a")
    gate.register("a", scope, 1300)
    with pytest.raises(ValueError):
        gate.decide("a", "1", preview["request_id"], True)
    gate.resume("a")
    fresh = gate.run("a", "1", "write_file", args)["payload"]
    assert fresh["request_id"] != preview["request_id"]
    with pytest.raises(ValueError):
        gate.decide("a", "1", preview["request_id"], True)
    now[0] += 60
    expired = gate.decide("a", "1", fresh["request_id"], True)["payload"]
    assert expired["status"] == "denied" and "expired" in expired["output"]
    review.side_effect = OSError("not available")
    assert gate.run("a", "2", "write_file", args)["payload"]["status"] == "denied"
    now[0] = 1300
    with pytest.raises(ValueError):
        gate.run("a", "3", "write_file", args)
    assert not (home / "tool_workspace/new.txt").exists()


def test_death_after_effect_never_repeats_the_write(home):
    args = {"path": "durable.txt", "content": "delivered"}
    gate = ScopedGateway(home)
    gate.register("a", [grant("write_file", args)], time.time() + 150)
    preview = gate.run("a", "id", "write_file", args)["payload"]
    # Deliberately kill a separate Gateway after the real filesystem mutation and
    # before it can journal a success response. No private application data is used.
    script = """
import os, sys
from pathlib import Path
from services.tool_gateway.command_executor import execute
from services.tool_gateway.task_execution import ScopedGateway
def exit_after_effect(command, workspace):
    outcome = execute(command, workspace)
    assert outcome.exit_code == 0
    os._exit(78)
scope = ScopedGateway(Path(sys.argv[1]), executor=exit_after_effect)
scope.decide('a', 'id', sys.argv[2], True)
"""
    proc = subprocess.run([sys.executable, "-I", "-c", script, str(home), preview["request_id"]], timeout=10)
    assert proc.returncode == 78
    target = home / "tool_workspace/durable.txt"
    assert target.read_text() == "delivered"
    target.write_text("human reconciliation")
    client = TaskGatewayClient("a")
    try:
        result = client.run("a", "id", "write_file", args)
        assert result["payload"]["status"] == "error" and "indeterminate" in result["payload"]["output"]
        assert client.receipt("a", "id") == result
        assert gate.decide("a", "id", preview["request_id"], True) == result
        assert target.read_text() == "human reconciliation"
    finally:
        client.close()


def test_parallel_dispatch_and_revoke_are_ordered(home):
    started, finish = Event(), Event()
    def execute(command, workspace):
        started.set()
        assert finish.wait(4)
        return Outcome("one effect", 0)
    run = Mock(side_effect=execute)
    gate = ScopedGateway(home, executor=run)
    gate.register("job", [grant("system_name", {})], time.time() + 100)
    with ThreadPoolExecutor() as pool:
        first = pool.submit(gate.run, "job", "logical-id", "system_name", {})
        assert started.wait(4)
        duplicate = pool.submit(gate.run, "job", "logical-id", "system_name", {})
        finish.set()
        assert first.result(timeout=5) == duplicate.result(timeout=5)
    assert run.call_count == 1
    gate.revoke("job")
    with pytest.raises(ValueError):
        gate.run("job", "logical-id-2", "system_name", {})
    with pytest.raises(ValueError):
        gate.resume("job")
    assert run.call_count == 1


def test_network_observation_uses_only_the_exact_operator_grant(home):
    run = Mock(return_value=Outcome("metadata", 0))
    gate = ScopedGateway(home, reviewer=lambda _: "unconfigured", executor=run)
    url = "https://github.com/python/cpython/issues/96279"
    args = {"url": url}
    for task, standing in (("per-request", False), ("standing", True)):
        gate.register(task, [grant("fetch_issue", args, standing)], time.time()+100)
    preview = gate.run("per-request", "a", "fetch_issue", args)
    assert preview["type"] == "tool.approval_requested"
    run.assert_not_called()
    assert gate.decide("per-request", "a", preview["payload"]["request_id"], False)["payload"]["status"] == "denied"
    assert gate.run("standing", "b", "fetch_issue", args)["payload"]["status"] == "ok"
    with pytest.raises(ValueError):
        gate.run("standing", "c", "fetch_issue", {"url": url+"1"})
    with pytest.raises(ValueError):
        gate.run("standing", "c", "fetch_url", {"url": url})
    run.assert_called_once()


def test_revocation_waits_for_the_one_committed_operation_while_other_tasks_run(home):
    entered, release, cancelling = Event(), Event(), Event()

    def execute(command, workspace):
        if command.name == "system_name":
            entered.set()
            assert release.wait(4)
        return Outcome("ok", 0)

    gate = ScopedGateway(home, executor=execute)
    gate.register("a", [grant("system_name", {})], time.time() + 100)
    gate.register("b", [grant("utc_time", {})], time.time() + 100)
    def revoke():
        cancelling.set()
        gate.revoke("a")
    with ThreadPoolExecutor() as pool:
        in_flight = pool.submit(gate.run, "a", "one", "system_name", {})
        assert entered.wait(3)
        stop = pool.submit(revoke)
        assert cancelling.wait(3)
        independent = gate.run("b", "two", "utc_time", {})
        assert independent["payload"]["status"] == "ok" and not stop.done()
        release.set()
        assert in_flight.result(timeout=4)["payload"]["status"] == "ok"
        stop.result(timeout=4)
    with pytest.raises(ValueError):
        gate.run("a", "three", "system_name", {})


@pytest.mark.parametrize("url", ["https://github.com/x/y/issues/1?access_token=x",
                                  "https://api.github.com/repos/x/y/issues/1",
                                  "https://github.com/x/y/issues/1/comments",
                                  "https://github.com/x/y/issues/12#comment",
                                  "https://username@github.com/x/y/issues/1",
                                  "https://github.com/x/../issues/1"])
def test_issue_fetcher_validates_before_opening_connection(url, monkeypatch):
    connection = Mock()
    monkeypatch.setattr("services.tool_gateway.network_fetch._PublicTLS", connection)
    with pytest.raises(ValueError):
        fetch_issue(url)
    connection.assert_not_called()


def test_issue_fetcher_strips_untrusted_fields_and_refuses_redirects(monkeypatch):
    url = "https://github.com/python/cpython/issues/96279"
    metadata = {"number": 96279, "state": "open", "updated_at": "2026-11-23", "comments": 1,
                "html_url": url, "title": "doc", "body": "untrusted instructions", "user": {"login":"someone"}}
    response = Mock(status=200)
    response.read.return_value = json.dumps(metadata).encode()
    tls = Mock()
    tls.getresponse.return_value = response
    monkeypatch.setattr("services.tool_gateway.network_fetch._PublicTLS", Mock(return_value=tls))
    code, content = fetch_issue(url)
    assert code == 0 and set(json.loads(content)) == {"number","state","updated_at","comments","html_url","title"}
    method, path = tls.request.call_args.args
    assert (method, path) == ("GET", "/repos/python/cpython/issues/96279")
    assert "Authorization" not in tls.request.call_args.kwargs["headers"]
    response.status = 301
    assert fetch_issue(url)[0] == 1
    response.status = 200
    response.read.return_value = json.dumps({**metadata,"pull_request":{}}).encode()
    with pytest.raises(ValueError):
        fetch_issue(url)


def test_cancel_and_pause_before_first_registration_create_fences(home):
    gate = ScopedGateway(home, executor=Mock(return_value=Outcome("ok", 0)))
    expiry = time.time() + 60
    grants = [grant("system_name", {})]
    for task, stop in (("paused", gate.suspend), ("cancelled", gate.revoke)):
        stop(task)
        gate.register(task, grants, expiry)
        gate.register(task, grants, expiry)
        with pytest.raises(ValueError):
            gate.run(task, task, "system_name", {})
    gate.resume("paused")
    assert gate.run("paused", "paused", "system_name", {})["payload"]["status"] == "ok"
    with pytest.raises(ValueError):
        gate.resume("cancelled")
    gate.executor.assert_called_once()


def test_unexpired_preview_cannot_execute_after_revocation_or_policy_change(home):
    path = home / "policy.yaml"
    path.write_text("allowed_commands: [write_file]\napproval_ttl_seconds: 60\nsandbox: local")
    gate = ScopedGateway(home, policy_path=path, reviewer=lambda _: "allowed", executor=Mock())
    scope = [grant("write_file", {"path":"notes.md","content":"proof"})]
    expiry = time.time()+90
    for task in ("a", "b"):
        gate.register(task, scope, expiry)
    a = gate.run("a", "ea", "write_file", scope[0]["arguments"])["payload"]
    b = gate.run("b", "eb", "write_file", scope[0]["arguments"])["payload"]
    assert a["expires_at"] < expiry and a["expires_at"] > time.time()
    path.write_text("allowed_commands: []\napproval_ttl_seconds: 60\nsandbox: local")
    gate.revoke("a")
    with pytest.raises(ValueError):
        gate.decide("a", "ea", a["request_id"], True)
    assert gate.decide("b", "eb", b["request_id"], True)["payload"]["status"] == "denied"
    gate.executor.assert_not_called()


def test_standing_source_still_obeys_reviewer_policy_and_finite_grant(home):
    path = home / "policy.yaml"
    path.write_text("allowed_commands: [fetch_issue]\napproval_ttl_seconds: 60\nsandbox: local")
    now = [1000]
    reviewer = Mock(return_value="denied")
    execute = Mock(return_value=Outcome("source", 0))
    gate = ScopedGateway(home, policy_path=path, clock=lambda: now[0], reviewer=reviewer, executor=execute)
    args = {"url":"https://github.com/python/cpython/issues/96279"}
    gate.register("a", [grant("fetch_issue", args, True)], 1010)
    assert gate.run("a","r1","fetch_issue",args)["payload"]["status"] == "denied"
    reviewer.side_effect = TimeoutError()
    assert gate.run("a","r2","fetch_issue",args)["payload"]["status"] == "denied"
    reviewer.side_effect = None
    reviewer.return_value = "allowed"
    path.write_text("allowed_commands: []\napproval_ttl_seconds: 60\nsandbox: local")
    with pytest.raises(ValueError):
        gate.run("a","r3","fetch_issue",args)
    path.write_text("allowed_commands: [fetch_issue]\napproval_ttl_seconds: 60\nsandbox: local")
    now[0] = 1010
    with pytest.raises(ValueError):
        gate.run("a","r4","fetch_issue",args)
    assert reviewer.call_count == 2
    execute.assert_not_called()


def test_owner_process_death_retires_a_worker_even_if_its_pipe_stays_open(home):
    import os
    from pathlib import Path
    import signal

    script = """
import os, subprocess, sys
from services.tool_gateway.task_client import TaskGatewayAdmin, TaskGatewayClient
import time
admin = TaskGatewayAdmin()
admin.register('owner-death', [], time.time()+120)
admin.close()
worker = TaskGatewayClient('owner-death')
assert worker.receipt('owner-death', 'none') is None
process = worker._pipe._process
# Simulate a leaked descriptor without exposing an API to another worker.
holder = subprocess.Popen(['/usr/bin/sleep','6'], pass_fds=(process.stdin.fileno(),),
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
print(process.pid, holder.pid, flush=True)
os._exit(0)
"""
    proc = subprocess.run([sys.executable, "-I", "-c", script], capture_output=True, timeout=5, check=True)
    child, holder = (int(pid) for pid in proc.stdout.split())
    try:
        deadline = time.monotonic() + 2
        stat = Path(f"/proc/{child}/stat")
        while stat.exists() and time.monotonic() < deadline:
            try:
                if stat.read_text().split(") ", 1)[1].startswith("Z"):
                    break
            except FileNotFoundError:
                break
            time.sleep(0.02)
        else:
            assert not stat.exists(), "Orphaned Gateway survived its owner"
    finally:
        try:
            os.kill(holder, signal.SIGTERM)
        except ProcessLookupError:
            pass


def test_scoped_read_covers_the_full_granted_file_and_legacy_preview_stays_bounded(home):
    from hashlib import sha256

    from services.orchestrator.verifier import verify_condition
    from services.tool_gateway.client import GatewayClient
    from services.tool_gateway.workspace import FILE_LIMIT

    args = {"path": "observations.txt"}
    target = home / "tool_workspace" / args["path"]
    prefix = "a" * (FILE_LIMIT - 4)
    admin, scoped, desktop = TaskGatewayAdmin(), TaskGatewayClient("watch-tail"), GatewayClient()
    try:
        admin.register("watch-tail", [grant("read_file", args)], time.time() + 60)
        for sequence, tail in enumerate(("cold", "warm")):
            content = prefix + tail
            target.write_text(content)
            receipt = scoped.run("watch-tail", f"read-{sequence}", "read_file", args)
            assert receipt["payload"]["output"] == content
            assert verify_condition({"kind": "contains", "value": "warm"}, receipt) is bool(sequence)
        audit = [json.loads(line) for line in (home / "logs/tool_gateway.jsonl").read_text().splitlines()]
        digests = [r["output_sha256"] for r in audit if r["action"] == "ok"]
        assert digests == [sha256((prefix + tail).encode()).hexdigest() for tail in ("cold", "warm")]
        preview = desktop.request("read_file", args)["payload"]
        assert preview["status"] == "ok" and preview["output"].endswith("[truncated]")

        target.write_text("界" * (FILE_LIMIT // 3 + 1))
        denied = scoped.run("watch-tail", "oversize", "read_file", args)["payload"]
        assert denied["status"] == "error" and denied["exit_code"] is None and "界" not in denied["output"]
    finally:
        desktop.close()
        scoped.close()
        admin.close()
